"""Persist SMTP settings and submit confirmed price alerts from an outbox."""

from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.headerregistry import Address
from email.errors import HeaderParseError
from email.message import EmailMessage
import ipaddress
from itertools import groupby
import re
import smtplib
import sqlite3
import ssl
import sys
import time
import unicodedata

from catalog_rules import TIER_LABELS, pricing_window
import product_filter
from shop_catalog import BASE_16688, is_16688_offer


BEIJING = timezone(timedelta(hours=8))
DEFAULT_HOST = "smtp.qq.com"
DEFAULT_PORT = 465
DEFAULT_SECURITY = "ssl"
MAX_ATTEMPTS = 3
SMTP_TIMEOUT = 12
ABANDONED_AFTER = 120
SERVER_FIELDS = ("sender", "host", "port", "security")
CONFIG_FIELDS = ("recipient", *SERVER_FIELDS, "enabled", "secret")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PLATFORM_16688_DISABLED = "16688 已关闭"
LATEST_ALERT_FIELDS = """o.title AS inventory_title,q.title AS quoted_title,
    o.url AS inventory_url,o.scope AS inventory_scope,o.is_16688 AS inventory_is_16688,
    q.url AS quoted_url,q.scope AS quoted_scope,q.is_16688 AS quoted_is_16688"""
ALERT_TITLE_JOINS = """LEFT JOIN offers o ON o.id=COALESCE(a.inventory_offer_id,e.inventory_offer_id)
    LEFT JOIN offers q ON q.id=COALESCE(a.price_offer_id,e.price_offer_id)"""


class _Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(protect, value):
    if sys.platform != "win32":
        raise OSError("保存 SMTP 授权码需要 Windows 用户配置")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    description = ctypes.c_wchar_p if protect else ctypes.POINTER(ctypes.c_wchar_p)
    operation.argtypes = [ctypes.POINTER(_Blob), description, ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    operation.restype = wintypes.BOOL
    source = ctypes.create_string_buffer(value)
    input_blob = _Blob(len(value), ctypes.addressof(source))
    result = _Blob()
    try:
        if not operation(ctypes.byref(input_blob), "TeamShopPriceMonitor SMTP" if protect else None,
                         None, None, None, 1, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(result.data, result.length)
    finally:
        if protect:
            ctypes.memset(input_blob.data, 0, input_blob.length)
        if result.data:
            if not protect:
                ctypes.memset(result.data, 0, result.length)
            free(result.data)


def _address(value, label, *, required):
    value = str(value or "").strip()
    if not value and not required:
        return ""
    try:
        if len(value) > 254 or any(not 33 <= ord(ch) <= 126 for ch in value):
            raise ValueError
        parsed = Address(addr_spec=value)
        if not parsed.username or not parsed.domain or parsed.addr_spec != value:
            raise ValueError
    except (ValueError, HeaderParseError):
        raise ValueError(f"请输入有效的{label}邮箱地址") from None
    return value


def _host_name(value):
    host = str(value or "").strip().lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("请输入有效的 SMTP 主机名") from None
    if len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("请输入有效的 SMTP 主机名")
    return host


def _config(db):
    return db.execute("SELECT * FROM email_preferences WHERE id=1").fetchone()


def init_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS email_preferences(
        id INTEGER PRIMARY KEY CHECK(id=1), recipient TEXT NOT NULL DEFAULT '', sender TEXT NOT NULL DEFAULT '',
        host TEXT NOT NULL DEFAULT 'smtp.qq.com', port INTEGER NOT NULL DEFAULT 465,
        security TEXT NOT NULL DEFAULT 'ssl', enabled INTEGER NOT NULL DEFAULT 0,
        secret BLOB, updated_at REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS email_delivery(
        alert_id INTEGER PRIMARY KEY, confirmed_round INTEGER NOT NULL, attempted_round INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending',
        last_attempt REAL, sent_at REAL, error TEXT NOT NULL DEFAULT '',
        inventory_offer_id INTEGER, price_offer_id INTEGER)""")
    columns = {column[1] for column in db.execute("PRAGMA table_info(email_delivery)")}
    for name in ("inventory_offer_id", "price_offer_id"):
        if name not in columns:
            db.execute(f"ALTER TABLE email_delivery ADD COLUMN {name} INTEGER")
    db.execute("CREATE TABLE IF NOT EXISTS email_alerted(product_key TEXT PRIMARY KEY)")
    db.execute("INSERT OR IGNORE INTO email_preferences(id,host,port,security,enabled) VALUES(1,?,?,?,0)",
               (DEFAULT_HOST, DEFAULT_PORT, DEFAULT_SECURITY))
    db.execute("CREATE INDEX IF NOT EXISTS email_delivery_ready ON email_delivery(state,confirmed_round,attempted_round)")
    db.execute("CREATE INDEX IF NOT EXISTS email_delivery_attempted_round ON email_delivery(attempted_round)")


def preferences(db):
    record = _config(db)
    return {name: record[name] for name in CONFIG_FIELDS if name not in ("secret", "enabled")} | {
        "enabled": bool(record["enabled"]), "has_secret": bool(record["secret"]),
    }


def configure(db, recipient, sender, host, port, security, enabled, password=None):
    if not isinstance(enabled, bool):
        raise ValueError("邮件开关设置无效")
    recipient = _address(recipient, "收件", required=enabled)
    sender = _address(sender, "发件", required=enabled or password is not None)
    host = _host_name(host)
    try:
        port_number = int(str(port))
    except (ValueError, TypeError):
        raise ValueError("SMTP 端口必须是 1 到 65535 的整数") from None
    if not 1 <= port_number <= 65535:
        raise ValueError("SMTP 端口必须是 1 到 65535 的整数")
    security = str(security).strip().lower()
    if security not in ("ssl", "starttls"):
        raise ValueError("SMTP 安全方式请选择 SSL/TLS 或 STARTTLS")

    before = _config(db)
    settings = dict(recipient=recipient, sender=sender, host=host, port=port_number,
                    security=security, enabled=int(enabled))
    same_server = all(settings[name] == before[name] for name in SERVER_FIELDS)
    secret = before["secret"] if same_server else None
    if password is not None:
        if not isinstance(password, str) or not password or any(ch in password for ch in "\r\n\0"):
            raise ValueError("请输入有效的 SMTP 授权码")
        try:
            secret = _dpapi(True, password.encode("utf-8"))
        except OSError:
            raise ValueError("Windows 无法保存 SMTP 授权码") from None
    if enabled and not secret:
        raise ValueError("启用邮件前，请先填写发件邮箱的 SMTP 授权码")
    settings["secret"] = secret
    if any(settings[name] != before[name] for name in CONFIG_FIELDS):
        db.execute("""UPDATE email_preferences SET recipient=:recipient,sender=:sender,host=:host,
            port=:port,security=:security,enabled=:enabled,secret=:secret,updated_at=:updated_at WHERE id=1""",
            dict(settings, updated_at=time.time()))
        if not enabled or not same_server or before["recipient"] != recipient:
            cancel_pending(db, "邮件设置已变更" if enabled else "到价邮件已暂停")
        if before["recipient"] != recipient:
            db.execute("DELETE FROM email_alerted")
    return preferences(db)


def enabled(db):
    return db.execute("SELECT enabled FROM email_preferences WHERE id=1").fetchone()[0] == 1


def alerts_16688_enabled(db):
    setting = db.execute("SELECT enabled FROM platform_options WHERE host=?",
                         (BASE_16688.removeprefix("https://"),)).fetchone()
    return setting is not None and setting[0] == 1


def is_16688_alert(row):
    alert = dict(row)
    if is_16688_offer(alert) or is_16688_offer({"url": product_filter.key_for(alert)[0]}):
        return True
    return any(is_16688_offer({"url": alert.get(f"{side}_url"),
                               "scope": alert.get(f"{side}_scope"),
                               "is_16688": alert.get(f"{side}_is_16688")})
               for side in ("inventory", "quoted"))


def needs_initial_alert(db, key):
    return db.execute("SELECT 1 FROM email_alerted WHERE product_key=?", (key,)).fetchone() is None


def queue_alert(db, alert_id, revision, key, inventory_offer_id, price_offer_id):
    db.execute("""INSERT INTO email_delivery(alert_id,confirmed_round,inventory_offer_id,price_offer_id)
        VALUES(?,?,?,?)""", (alert_id, revision, inventory_offer_id, price_offer_id))
    db.execute("INSERT OR IGNORE INTO email_alerted(product_key) VALUES(?)", (key,))


def cancel_pending(db, reason, product_key=None, *, other_price=None, tier=None):
    clauses = ["state IN ('pending','claimed')"]
    values = [reason]
    if product_key is not None:
        price_clause = " AND price<>?" if other_price is not None else ""
        clauses.append(f"alert_id IN (SELECT id FROM market_alerts WHERE product_key=?{price_clause})")
        values.append(product_key)
        if other_price is not None:
            values.append(other_price)
    if tier is not None:
        clauses.append("alert_id IN (SELECT id FROM market_alerts WHERE tier=?)")
        values.append(tier)
    where = " AND ".join(clauses)
    db.execute(f"UPDATE email_delivery SET state='closed',error=? WHERE {where}", values)


def cancel_alert(db, alert_id, reason):
    db.execute("""UPDATE email_delivery SET state='closed',error=?
        WHERE alert_id=? AND state IN ('pending','claimed')""", (reason, alert_id))


def filter_pending(db, tier, qualifies):
    pending = db.execute("""SELECT e.alert_id,a.price FROM email_delivery e
        JOIN market_alerts a ON a.id=e.alert_id WHERE e.state IN ('pending','claimed') AND a.tier=?""",
        (tier,)).fetchall()
    db.executemany("UPDATE email_delivery SET state='closed',error='现价未满足提醒规则' WHERE alert_id=?",
                   ((record["alert_id"],) for record in pending if not qualifies(record["price"])))


def reconfirm(db, product_key, price, revision, inventory_offer_id, price_offer_id):
    db.execute("""UPDATE email_delivery SET confirmed_round=?,inventory_offer_id=?,price_offer_id=?
        WHERE state IN ('pending','claimed','sending')
        AND alert_id IN (SELECT id FROM market_alerts WHERE product_key=? AND price=?)""",
        (revision, inventory_offer_id, price_offer_id, product_key, price))


def maintain_outbox(db, timestamp):
    db.execute("DELETE FROM email_delivery WHERE alert_id NOT IN (SELECT id FROM market_alerts)")
    # A newer completed round can use a claimed item that never reached SMTP DATA.
    db.execute("""UPDATE email_delivery SET state='pending',error='等待新一轮核实报价'
        WHERE state='claimed' AND attempted_round<(SELECT revision FROM market_round WHERE id=1)""")
    db.execute("""UPDATE email_delivery SET state='closed',error='报价已过期'
        WHERE state='pending' AND alert_id IN (SELECT id FROM market_alerts WHERE expires_at<=?)""", (timestamp,))
    # Retrying an interrupted DATA submission could duplicate a delivered email.
    db.execute("""UPDATE email_delivery SET state='unknown',error='上次邮件提交结果不明'
        WHERE state='sending' AND last_attempt<=?""", (timestamp - ABANDONED_AFTER,))


def _pending_round(db):
    # A recorded attempt reserves the whole round, including attempts made by
    # older builds that sent each product individually.
    return db.execute("""SELECT r.revision FROM email_delivery e
        JOIN market_round r ON r.id=1 AND r.revision=e.confirmed_round
        WHERE e.state='pending' AND e.attempted_round<e.confirmed_round AND e.attempts<?
        AND NOT EXISTS(SELECT 1 FROM email_delivery old WHERE old.attempted_round=r.revision) LIMIT 1""",
        (MAX_ATTEMPTS,)).fetchone()


def has_pending(db):
    return _pending_round(db) is not None


def _claim(connect, now_fn):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        timestamp = now_fn().timestamp()
        config = _config(db)
        if not config["enabled"] or not config["secret"]:
            return None
        row = _pending_round(db)
        if row is None:
            return None
        revision = row["revision"]
        claimed = db.execute("""UPDATE email_delivery SET state='claimed',attempted_round=?,last_attempt=?,error=''
            WHERE state='pending' AND confirmed_round=? AND attempted_round<confirmed_round AND attempts<?
            AND alert_id IN (SELECT id FROM market_alerts WHERE expires_at>?)""",
            (revision, timestamp, revision, MAX_ATTEMPTS, timestamp)).rowcount
        return (revision, dict(config)) if claimed else None


def _matching_title(left, right):
    def normalized(title):
        return "".join(unicodedata.normalize("NFKC", title).split()).casefold()

    return bool(left and right) and normalized(left) == normalized(right)


def _current_total(row):
    price, currency = row["inventory_price"], row["inventory_currency"]
    if not price:
        if (row["quoted_stock"] != 1 or not row["quoted_seen"] or row["quoted_stale"]
                or not _matching_title(row["inventory_title"], row["quoted_title"])):
            return ""
        price, currency = row["quoted_price"], row["quoted_currency"]
    if not price or (currency or "").upper() not in ("CNY", "RMB"):
        return ""
    try:
        return format(Decimal(price) * Decimal(str(row["min_qty"] or 1)), ".2f")
    except InvalidOperation:
        return ""


def _invalid_quote(row, now):
    if row["expires_at"] <= now.timestamp():
        return "closed", "报价已过期"
    if not row["in_stock"] or row["current_price"] != row["price"]:
        return "closed", "报价或库存已变动"
    if not row["enabled"] or not _qualifies(row["price"], row["threshold"], row["inclusive"]):
        return "closed", "现价未满足提醒规则"
    if row["inventory_offer_id"] is not None:
        if row["current_stock"] != 1 or not row["seen"]:
            return "pending", "未能核实当前库存"
        if _current_total(row) != row["price"]:
            return "pending", "最新起购总价已变化，等待重新核实"
        status, _, _ = pricing_window(row["inventory_title"], row["listed_at"] or None, now)
        if status:
            return "pending", status
    return None


def _prepare_batch(connect, revision, config, now_fn, stopped):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT revision,observed_at FROM market_round WHERE id=1").fetchone()
        if stopped() or current["revision"] != revision:
            _finish_batch(db, revision, "pending", "等待新一轮核实报价", now_fn().timestamp())
            return None
        latest_config = _config(db)
        if not latest_config["enabled"] or latest_config["updated_at"] != config["updated_at"]:
            _finish_batch(db, revision, "closed", "邮件设置已变更", now_fn().timestamp())
            return None
        now = now_fn()
        rows = db.execute(f"""SELECT a.id,a.product_key,a.tier,a.price,a.title,a.shop,a.source,a.url,a.reason,a.expires_at,
            rules.threshold,rules.inclusive,rules.enabled,s.in_stock,s.price AS current_price,
            e.inventory_offer_id,o.stock AS current_stock,o.seen,o.price AS inventory_price,o.min_qty,
            {LATEST_ALERT_FIELDS},o.listed_at,o.currency AS inventory_currency,
            q.price AS quoted_price,q.currency AS quoted_currency,q.stock AS quoted_stock,
            q.seen AS quoted_seen,q.source_stale AS quoted_stale
            FROM email_delivery e JOIN market_alerts a ON a.id=e.alert_id
            JOIN market_alert_rules rules ON rules.tier=a.tier
            LEFT JOIN market_alert_state s ON s.product_key=a.product_key
            {ALERT_TITLE_JOINS}
            WHERE e.state='claimed' AND e.attempted_round=? AND e.confirmed_round=?
            ORDER BY a.tier,CAST(a.price AS REAL),a.id""", (revision, revision)).fetchall()
        blocked = product_filter.blocked_keys(db)
        enabled_16688 = alerts_16688_enabled(db)
        selected, excluded = [], []
        for row in rows:
            if not enabled_16688 and is_16688_alert(row):
                reason = PLATFORM_16688_DISABLED
            else:
                reason = product_filter.alert_exclusion(db, row, blocked=blocked)
            result = ("closed", reason) if reason else _invalid_quote(row, now)
            if result is not None:
                excluded.append((*result, row["id"]))
            else:
                selected.append(row)
        db.executemany("UPDATE email_delivery SET state=?,error=? WHERE alert_id=?", excluded)
        if not selected:
            return None
        db.executemany("UPDATE email_delivery SET state='sending' WHERE alert_id=?",
                       ((row["id"],) for row in selected))
        return current["observed_at"], selected


def _qualifies(price, threshold, inclusive):
    # Stored prices are normalized decimal amounts. Compare without float rounding.
    price, threshold = Decimal(price), Decimal(threshold)
    return price <= threshold if inclusive else price < threshold


def _finish_batch(db, revision, outcome, detail, timestamp, *, count_attempt=False):
    db.execute("""UPDATE email_delivery SET
        state=CASE WHEN :state='pending' AND attempts+:count_attempt>=:max_attempts THEN 'failed' ELSE :state END,
        attempts=attempts+:count_attempt,sent_at=:sent_at,error=:detail
        WHERE state IN ('claimed','sending') AND attempted_round=:revision""",
        dict(state=outcome, count_attempt=int(count_attempt), max_attempts=MAX_ATTEMPTS,
             sent_at=timestamp if outcome == "sent" else None, detail=detail, revision=revision))


@contextmanager
def _open_server(config, password):
    context = ssl.create_default_context()
    host, port, security = (config[name] for name in ("host", "port", "security"))
    if security == "ssl":
        server = smtplib.SMTP_SSL(host, port, context=context, timeout=SMTP_TIMEOUT)
    else:
        server = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
    try:
        if security == "starttls":
            server.starttls(context=context)
            server.ehlo()
        server.login(config["sender"], password)
        yield server
    finally:
        with suppress(OSError):
            server.quit()
        with suppress(OSError):
            server.close()


def _message(config, subject, body):
    message = EmailMessage()
    message["From"] = config["sender"]
    message["To"] = config["recipient"]
    message["Subject"] = subject
    message.set_content(body, charset="utf-8")
    return message


def _smtp_failure(error, *, sending):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return "failed", "SMTP 认证失败，请检查发件邮箱和授权码"
    if isinstance(error, ssl.SSLCertVerificationError):
        return "failed", "SMTP 服务器证书验证失败"
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return "failed", "SMTP 服务器不支持所选的加密或认证方式"
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        retry = any(400 <= code < 500 for code, _ in error.recipients.values())
        return ("pending" if retry else "failed"), "SMTP 拒绝了收件地址"
    if isinstance(error, smtplib.SMTPResponseException):
        stage = "邮件" if sending else "连接"
        retry = 400 <= error.smtp_code < 500
        return ("pending" if retry else "failed"), f"SMTP 暂未接收{stage}" if retry else f"SMTP 拒绝了{stage}"
    if isinstance(error, OSError):
        return ("unknown", "邮件提交结果不明") if sending else ("pending", "SMTP 连接失败，请检查网络与服务器设置")
    return ("unknown", "邮件提交结果不明") if sending else ("failed", "无法连接或登录 SMTP 服务器")


def _submit(config, compose):
    if not config["recipient"] or not config["sender"] or not config["secret"]:
        return "failed", "请先保存收件、发件邮箱和 SMTP 授权码"
    try:
        password = _dpapi(False, config["secret"]).decode("utf-8")
    except (OSError, UnicodeError):
        return "failed", "Windows 无法读取授权码，请在当前账号下重新填写"
    sending = False
    try:
        with _open_server(config, password) as server:
            message = compose()
            if message is None:
                return None, ""
            sending = True
            if server.send_message(message):
                return "failed", "SMTP 拒绝了收件地址"
    except Exception as error:
        return _smtp_failure(error, sending=sending)
    return "sent", ""


def test(connect):
    with connect() as db:
        config = dict(_config(db))
    outcome, detail = _submit(config, lambda: _message(config, "价格监控测试邮件", "这是一封价格监控测试邮件。"))
    return outcome == "sent", detail or "SMTP 服务器已接收测试邮件"


def _summary_message(config, observed_at, alerts):
    subject = f"价格监控到价提醒 · {len(alerts)} 条"
    completion_time = datetime.fromtimestamp(observed_at, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"采样完成时间（北京时间） {completion_time}", f"本轮共有 {len(alerts)} 条报价达到提醒条件。"]
    for tier, entries in groupby(alerts, key=lambda row: row["tier"]):
        lines.extend(("", f"【{TIER_LABELS[tier]}】"))
        for index, item in enumerate(entries, 1):
            lines.extend((f"{index}. {item['title']}", f"   起购总价 ¥{item['price']} · {item['shop']} · {item['source']}",
                          f"   {item['reason']}", f"   {item['url']}"))
    return _message(config, subject, "\n".join(lines))


def deliver_pending(connect, now_fn, stopped=lambda: False):
    """Submit at most one summary for each completed round."""
    while not stopped() and (item := _claim(connect, now_fn)) is not None:
        revision, config = item

        def compose():
            try:
                prepared = _prepare_batch(connect, revision, config, now_fn, stopped)
            except sqlite3.Error:
                return None
            if prepared is None:
                return None
            observed_at, alerts = prepared
            return _summary_message(config, observed_at, alerts)

        outcome, detail = _submit(config, compose)
        with connect() as db:
            if outcome is None:
                # If the recheck could not run, defer the claimed rows until the
                # next confirmation. Explicit exclusions have already been closed.
                _finish_batch(db, revision, "pending", "等待新一轮核实报价", now_fn().timestamp())
            else:
                _finish_batch(db, revision, outcome, detail, now_fn().timestamp(), count_attempt=True)


def delivery_label(state, *, expiry=None, now=None):
    if state in ("pending", "claimed") and now is not None and expiry is not None and expiry <= now:
        return "邮件已失效"
    return {"sent": "SMTP 已接收", "claimed": "邮件准备中", "sending": "邮件提交中", "pending": "邮件待核实",
            "failed": "邮件发送失败", "closed": "邮件已取消", "unknown": "邮件结果不明"}.get(state, "")


def status(db):
    latest = db.execute("""SELECT state,last_attempt,error FROM email_delivery
        WHERE last_attempt IS NOT NULL
        ORDER BY last_attempt DESC,state='sent' DESC,state IN ('sending','failed','unknown') DESC,
                 state='closed',attempts DESC,alert_id DESC LIMIT 1""").fetchone()
    last_sent = db.execute("SELECT MAX(sent_at) FROM email_delivery").fetchone()[0]

    def stamp(value):
        return datetime.fromtimestamp(value, BEIJING).strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""

    return {"last_attempt": stamp(latest["last_attempt"]) if latest else "", "last_success": stamp(last_sent),
            "last_error": latest["error"] if latest else "", "state": delivery_label(latest["state"]) if latest else ""}
