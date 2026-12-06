"""Persist price minima and confirmed low-price notifications."""

from collections.abc import Mapping
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import gcd

from catalog_rules import TIER_LABELS
import mail_delivery
import product_filter
from shop_catalog import is_16688_offer
import trend_history


BEIJING = timezone(timedelta(hours=8))
REFRESH_SECONDS = 5 * 60
LEGACY_BUCKET_SECONDS = 2 * 60
HISTORY_SECONDS = 14 * 24 * 60 * 60
ALERT_SECONDS = 20 * 60
CLAIM_SECONDS = 60
MAX_ATTEMPTS = 3
PRICE_LIMIT = Decimal("15")


def init_metrics(db):
    db.execute("""CREATE TABLE IF NOT EXISTS market_round(
        id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, observed_at REAL)""")
    db.execute("INSERT OR IGNORE INTO market_round VALUES(1,0,NULL)")
    db.execute(f"""CREATE TABLE IF NOT EXISTS market_minimums(
        tier INTEGER NOT NULL, metric TEXT NOT NULL, bucket INTEGER NOT NULL, value TEXT NOT NULL,
        title TEXT NOT NULL, shop TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL,
        observed_at REAL NOT NULL, qualifier TEXT NOT NULL DEFAULT '',
        cadence_seconds INTEGER NOT NULL DEFAULT {LEGACY_BUCKET_SECONDS}, PRIMARY KEY(tier,metric,bucket))""")
    minimum_columns = {column[1] for column in db.execute("PRAGMA table_info(market_minimums)")}
    if "qualifier" not in minimum_columns:
        db.execute("ALTER TABLE market_minimums ADD COLUMN qualifier TEXT NOT NULL DEFAULT ''")
    if "cadence_seconds" not in minimum_columns:
        db.execute(f"ALTER TABLE market_minimums ADD COLUMN cadence_seconds INTEGER NOT NULL DEFAULT {LEGACY_BUCKET_SECONDS}")
    db.execute("CREATE INDEX IF NOT EXISTS market_minimum_time ON market_minimums(observed_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS market_alert_preferences(
        id INTEGER PRIMARY KEY CHECK(id=1), threshold TEXT NOT NULL,
        inclusive INTEGER NOT NULL, enabled INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO market_alert_preferences VALUES(1,?,0,1)",
               (format(PRICE_LIMIT, ".2f"),))
    db.execute("""CREATE TABLE IF NOT EXISTS market_alert_rules(
        tier INTEGER PRIMARY KEY, threshold TEXT NOT NULL, inclusive INTEGER NOT NULL, enabled INTEGER NOT NULL)""")
    db.executemany("""INSERT OR IGNORE INTO market_alert_rules(tier,threshold,inclusive,enabled)
        SELECT ?,threshold,inclusive,enabled FROM market_alert_preferences WHERE id=1""",
        ((tier,) for tier in TIER_LABELS))
    db.execute("""CREATE TABLE IF NOT EXISTS market_alert_state(
        product_key TEXT PRIMARY KEY, in_stock INTEGER NOT NULL, price TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_alerts(
        id INTEGER PRIMARY KEY, product_key TEXT NOT NULL, tier INTEGER NOT NULL, price TEXT NOT NULL,
        title TEXT NOT NULL, shop TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL,
        reason TEXT NOT NULL, event_at REAL NOT NULL, expires_at REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', delivery TEXT NOT NULL DEFAULT '待提交',
        confirmed_round INTEGER NOT NULL, claim_at REAL,
        attempts INTEGER NOT NULL DEFAULT 0, attempted_round INTEGER NOT NULL DEFAULT 0,
        inventory_offer_id INTEGER, price_offer_id INTEGER)""")
    alert_columns = {column[1] for column in db.execute("PRAGMA table_info(market_alerts)")}
    for name in ("inventory_offer_id", "price_offer_id"):
        if name not in alert_columns:
            db.execute(f"ALTER TABLE market_alerts ADD COLUMN {name} INTEGER")
    db.execute("CREATE INDEX IF NOT EXISTS market_alert_time ON market_alerts(event_at)")
    db.execute("CREATE INDEX IF NOT EXISTS market_alert_ready ON market_alerts(state,confirmed_round,id)")
    db.execute("""CREATE INDEX IF NOT EXISTS market_alert_product ON market_alerts(product_key)
        WHERE state IN ('pending','submitting')""")
    db.execute("CREATE INDEX IF NOT EXISTS market_alert_offer_price ON market_alerts(product_key,price)")
    mail_delivery.init_tables(db)
    trend_history.init_tables(db)


def _amount(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount.quantize(Decimal(".01"))
    except (InvalidOperation, ValueError):
        pass
    return None


def alert_preferences_by_tier(db):
    return {
        row["tier"]: {"threshold": row["threshold"], "inclusive": bool(row["inclusive"]),
                      "enabled": bool(row["enabled"])}
        for row in db.execute("SELECT tier,threshold,inclusive,enabled FROM market_alert_rules ORDER BY tier")
    }


def alert_preferences(db):
    """Read the first car's rule for callers of the original global interface."""
    return alert_preferences_by_tier(db)[1]


def _meets_threshold(total, preferences):
    threshold = Decimal(preferences["threshold"])
    return (preferences["enabled"] and total is not None and
            (total <= threshold if preferences["inclusive"] else total < threshold))


def _validated_alert_rule(threshold, inclusive, enabled):
    try:
        amount = Decimal(str(threshold).strip())
        if not amount.is_finite() or not 0 <= amount <= 1_000_000_000 or amount != amount.quantize(Decimal(".01")):
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        raise ValueError("请输入非负的提醒价格，最多保留两位小数。") from None
    if not isinstance(inclusive, bool) or not isinstance(enabled, bool):
        raise ValueError("提醒设置无效。")
    return {"threshold": format(abs(amount), ".2f"), "inclusive": inclusive, "enabled": enabled}


def set_alert_preferences(db, threshold, inclusive=False, enabled=True):
    """Apply one common rule through the original global interface."""
    settings = _validated_alert_rule(threshold, inclusive, enabled)
    _save_alert_rules(db, dict.fromkeys(TIER_LABELS, settings))
    return settings


def set_alert_preferences_by_tier(db, rules):
    if not isinstance(rules, Mapping):
        raise ValueError("提醒设置无效。")
    settings = {}
    for tier, rule in rules.items():
        if type(tier) is not int or tier not in TIER_LABELS:
            raise ValueError("请选择有效的商品类别。")
        if not isinstance(rule, Mapping) or set(rule) != {"threshold", "inclusive", "enabled"}:
            raise ValueError("提醒设置无效。")
        settings[tier] = _validated_alert_rule(**rule)
    return _save_alert_rules(db, settings)


def _save_alert_rules(db, updates):
    previous = alert_preferences_by_tier(db)
    for tier, settings in updates.items():
        _update_alert_rule(db, tier, previous[tier], settings)
    return previous | updates


def _update_alert_rule(db, tier, previous, settings):
    if settings == previous:
        return

    enabled = settings["enabled"]
    db.execute("UPDATE market_alert_rules SET threshold=?,inclusive=?,enabled=? WHERE tier=?",
               (settings["threshold"], settings["inclusive"], enabled, tier))
    # Forget only the deduplication entries for prices newly covered by the
    # rule. Existing product keys store [url, variant, tier].
    if enabled:
        records = db.execute("""SELECT product_key,price FROM market_alert_state WHERE in_stock=1
            AND CASE WHEN json_valid(product_key) THEN json_extract(product_key,'$[2]') END=?""", (tier,)).fetchall()
        db.executemany("DELETE FROM market_alert_state WHERE product_key=?",
                       ((record["product_key"],) for record in records
                        if _meets_threshold(_amount(record["price"]), settings)
                        and not _meets_threshold(_amount(record["price"]), previous)))
    reason = "低价提醒已暂停" if not enabled else "现价未满足新的提醒条件"
    records = db.execute("""SELECT id,price FROM market_alerts WHERE tier=?
        AND state IN ('pending','submitting')""", (tier,)).fetchall()
    db.executemany("UPDATE market_alerts SET state='closed',delivery=? WHERE id=?",
                   ((reason, record["id"]) for record in records
                    if not _meets_threshold(_amount(record["price"]), settings)))
    if enabled:
        mail_delivery.filter_pending(db, tier, lambda price: _meets_threshold(_amount(price), settings))
    else:
        mail_delivery.cancel_pending(db, reason, tier=tier)


def _beijing_text(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _metadata(row):
    return (row["title"], row["shop"], row["source"], row["url"])


def _expire_alerts(db, timestamp):
    db.execute("""UPDATE market_alerts SET state='closed',delivery='提醒已失效'
        WHERE state='pending' AND expires_at<=?""", (timestamp,))
    # A process may exit after the system accepted a notification. Replaying an
    # interrupted submission could show the same alert twice.
    db.execute("""UPDATE market_alerts SET state='closed',delivery='上次提交结果不明'
        WHERE state='submitting' AND (expires_at<=? OR claim_at<=?)""",
        (timestamp, timestamp - CLAIM_SECONDS))


def _invalidate(db, key, detail):
    db.execute("""UPDATE market_alerts SET state='closed',delivery=?
        WHERE product_key=? AND state IN ('pending','submitting')""", (detail, key))
    mail_delivery.cancel_pending(db, detail, key)


def _unsent_alerts(db):
    return db.execute(f"""SELECT a.*,{mail_delivery.LATEST_ALERT_FIELDS}
        FROM market_alerts a LEFT JOIN email_delivery e ON e.alert_id=a.id
        {mail_delivery.ALERT_TITLE_JOINS}
        WHERE a.state IN ('pending','submitting') OR e.state IN ('pending','claimed')""").fetchall()


def cancel_excluded_alerts(db):
    """Cancel unsent deliveries while keeping completed and unknown results."""
    blocked = product_filter.blocked_keys(db)
    for row in _unsent_alerts(db):
        exclusion = product_filter.alert_exclusion(db, row, blocked=blocked)
        if exclusion:
            _cancel_alert(db, row["id"], exclusion)


def cancel_16688_alerts(db):
    """Close unsent 16688 reminders after the platform is disabled."""
    if mail_delivery.alerts_16688_enabled(db):
        return
    for row in _unsent_alerts(db):
        if mail_delivery.is_16688_alert(row):
            _cancel_alert(db, row["id"], mail_delivery.PLATFORM_16688_DISABLED)


def _cancel_alert(db, alert_id, detail):
    db.execute("""UPDATE market_alerts SET state='closed',delivery=?,claim_at=NULL
        WHERE id=? AND state IN ('pending','submitting')""", (detail, alert_id))
    mail_delivery.cancel_alert(db, alert_id, detail)


def _record_available(db, row, total, revision, timestamp, expiry, preferences, email_enabled):
    key = row["key"]
    price = format(total, ".2f")
    inventory_offer_id = row.get("inventory_offer_id")
    price_offer_id = row.get("id")
    previous = db.execute("SELECT in_stock,price FROM market_alert_state WHERE product_key=?", (key,)).fetchone()
    db.execute("""INSERT INTO market_alert_state VALUES(?,1,?)
        ON CONFLICT(product_key) DO UPDATE SET in_stock=1,price=excluded.price""", (key, price))

    if not _meets_threshold(total, preferences):
        _invalidate(db, key, "现价未满足提醒条件" if preferences["enabled"] else "低价提醒已暂停")
        return

    db.execute("""UPDATE market_alerts SET state='closed',delivery='现价已变动'
        WHERE product_key=? AND state IN ('pending','submitting') AND price<>?""", (key, price))
    mail_delivery.cancel_pending(db, "现价已变动", key, other_price=price)
    db.execute("""UPDATE market_alerts AS a SET confirmed_round=?,expires_at=MIN(expires_at,?),
        title=?,shop=?,source=?,url=?,inventory_offer_id=?,price_offer_id=?
        WHERE product_key=? AND price=? AND (state IN ('pending','submitting') OR EXISTS(
            SELECT 1 FROM email_delivery e WHERE e.alert_id=a.id AND e.state IN ('pending','claimed','sending')))""",
        (revision, expiry, *_metadata(row), inventory_offer_id, price_offer_id, key, price))
    mail_delivery.reconfirm(db, key, price, revision, inventory_offer_id, price_offer_id)

    threshold = preferences["threshold"].rstrip("0").rstrip(".")
    if previous is None:
        condition = "不高于" if preferences["inclusive"] else "低于"
        reason = f"首次{condition} ¥{threshold}"
    elif not previous["in_stock"]:
        reason = "补货"
    elif not _meets_threshold(_amount(previous["price"]), preferences):
        reason = f"降至 ¥{threshold} 或更低" if preferences["inclusive"] else f"跌破 ¥{threshold}"
    elif total < Decimal(previous["price"]):
        reason = "降价"
    else:
        if not email_enabled or not mail_delivery.needs_initial_alert(db, key):
            return
        reason = None
    event = db.execute("""INSERT INTO market_alerts
        (product_key,tier,price,title,shop,source,url,reason,event_at,expires_at,confirmed_round,state,delivery,
         inventory_offer_id,price_offer_id)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, row["tier"], price, *_metadata(row), reason or "邮件启用后首次核实", timestamp, expiry, revision,
         "pending" if reason else "closed", "待提交" if reason else "仅邮件", inventory_offer_id, price_offer_id))
    if email_enabled:
        mail_delivery.queue_alert(db, event.lastrowid, revision, key, inventory_offer_id, price_offer_id)


def trend_bucket_width(cadence_seconds):
    # Bound grouping to five minutes without shifting consecutive scans into uneven bins.
    return cadence_seconds if cadence_seconds <= REFRESH_SECONDS else gcd(cadence_seconds, REFRESH_SECONDS)


def _minimum_bucket(db, timestamp, cadence_seconds):
    width = trend_bucket_width(cadence_seconds)
    start = int(timestamp) // width * width
    previous = db.execute("""SELECT bucket,cadence_seconds FROM market_minimums
        WHERE bucket>=? AND bucket<? ORDER BY bucket DESC LIMIT 1""", (start, start + width)).fetchone()
    if previous is None:
        return start
    # Preserve a point written at a different cadence, including older installations.
    return previous["bucket"] + (previous["cadence_seconds"] != cadence_seconds)


def finish_round(db, rows, now, *, cadence_seconds=REFRESH_SECONDS):
    """Record one completed refresh in the caller's database transaction."""
    timestamp = now.timestamp()
    updated = db.execute("""UPDATE market_round SET revision=revision+1,observed_at=?
        WHERE id=1 AND (observed_at IS NULL OR observed_at<=?)""", (timestamp, timestamp)).rowcount
    if not updated:
        return
    revision = db.execute("SELECT revision FROM market_round WHERE id=1").fetchone()[0]
    preferences = alert_preferences_by_tier(db)
    email_enabled = mail_delivery.enabled(db)
    bucket = _minimum_bucket(db, timestamp, cadence_seconds)
    cutoff = timestamp - HISTORY_SECONDS
    db.execute("DELETE FROM market_minimums WHERE observed_at<?", (cutoff,))
    db.execute("DELETE FROM market_alerts WHERE event_at<?", (cutoff,))
    _expire_alerts(db, timestamp)
    mail_delivery.maintain_outbox(db, timestamp)

    minimums = {}
    archive = defaultdict(list)
    blocked = product_filter.blocked_keys(db)
    enabled_16688 = mail_delivery.alerts_16688_enabled(db)
    for row in rows:
        if not enabled_16688 and is_16688_offer(row):
            continue
        if product_filter.automatic_exclusion(row):
            continue
        is_blocked = product_filter.is_blocked(blocked, row)
        key = row["key"]
        deadline = row.get("deadline")
        expires_at = min(timestamp + ALERT_SECONDS, deadline.timestamp()) if deadline else timestamp + ALERT_SECONDS
        if row["stock"] is False and not is_blocked:
            db.execute("""INSERT INTO market_alert_state VALUES(?,0,NULL)
                ON CONFLICT(product_key) DO UPDATE SET in_stock=0""", (key,))
            _invalidate(db, key, "已核实缺货")
            continue
        if expires_at <= timestamp:
            if not is_blocked:
                _invalidate(db, key, "商品已到期")
            continue
        if row["stock"] is not True:
            continue
        total = _amount(row["total_price"])
        if total is None:
            continue

        qualifier = row.get("qualifier") or ""
        eligible = row["eligible"] and not qualifier
        if eligible and not is_blocked:
            _record_available(db, row, total, revision, timestamp, expires_at, preferences[row["tier"]], email_enabled)
        if row.get("total_eligible", eligible):
            candidates = [("total", total, qualifier)]
        else:
            candidates = []
        if eligible and (hourly := _amount(row["hourly_price"])) is not None:
            candidates.append(("hourly", hourly, ""))
        if candidates:
            values = {metric: format(value, ".2f") for metric, value, _ in candidates}
            archive[row["tier"]].append((*_metadata(row), row.get("variant") or "",
                                        values.get("total"), values.get("hourly"), qualifier))
        for metric, value, note in candidates:
            slot = (row["tier"], metric)
            rank = (value, bool(note))
            if slot not in minimums or rank < minimums[slot][0]:
                minimums[slot] = (rank, row, note)

    for (tier, metric), (rank, row, qualifier) in minimums.items():
        old = db.execute("SELECT value,qualifier FROM market_minimums WHERE tier=? AND metric=? AND bucket=?",
                         (tier, metric, bucket)).fetchone()
        if old is None or rank < (Decimal(old["value"]), bool(old["qualifier"])):
            db.execute("""INSERT OR REPLACE INTO market_minimums
                (tier,metric,bucket,value,title,shop,source,url,observed_at,qualifier,cadence_seconds,variant)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tier, metric, bucket, format(rank[0], ".2f"), *_metadata(row), timestamp, qualifier,
                 cadence_seconds, row.get("variant") or ""))
    trend_history.save_round(db, revision, bucket, timestamp, archive, cutoff)


def trend(db, tier, metric, now):
    """Return observed minima. A bucket without a valid observation is absent."""
    if tier not in TIER_LABELS or metric not in ("total", "hourly"):
        raise ValueError("请选择有效的商品类别和价格类型")
    cutoff = now.timestamp() - HISTORY_SECONDS
    records = db.execute("""SELECT bucket,value,title,shop,source,url,observed_at,qualifier,cadence_seconds,variant
        FROM market_minimums WHERE tier=? AND metric=? AND observed_at>=? ORDER BY bucket""",
        (tier, metric, cutoff))
    points = trend_history.visible_points(db, records, tier, metric, cutoff)
    for point in points:
        point["checked_at"] = _beijing_text(point.pop("observed_at"))
    return points


def _alert_payload(record):
    alert = {name: record[name] for name in ("id", "tier", "price", "title", "shop", "source", "url", "reason", "delivery")}
    alert["checked_at"] = _beijing_text(record["event_at"])
    alert["expires_at"] = datetime.fromtimestamp(record["expires_at"], BEIJING).isoformat()
    return alert


def alerts(db, tier, now):
    timestamp = now.timestamp()
    records = db.execute("""SELECT a.*,r.revision,e.state AS email_state,e.error AS email_error
        FROM market_alerts a JOIN market_round r ON r.id=1 LEFT JOIN email_delivery e ON e.alert_id=a.id
        WHERE event_at>=? AND (? IS NULL OR tier=?) ORDER BY event_at DESC,a.id DESC""",
        (timestamp - HISTORY_SECONDS, tier, tier))
    result = []
    for record in records:
        alert = _alert_payload(record)
        if record["state"] == "pending" and record["expires_at"] <= timestamp:
            alert["delivery"] = "提醒已失效"
        elif record["state"] == "pending" and record["confirmed_round"] != record["revision"] and not record["attempts"]:
            alert["delivery"] = "等待再次核实"
        elif record["state"] == "submitting" and (
            record["expires_at"] <= timestamp or record["claim_at"] <= timestamp - CLAIM_SECONDS
        ):
            alert["delivery"] = "上次提交结果不明"
        alert["email_delivery"] = mail_delivery.delivery_label(record["email_state"], expiry=record["expires_at"],
                                                               now=timestamp)
        alert["email_error"] = record["email_error"] or ""
        result.append(alert)
    return result


def _claim_pending(connect, timestamp):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _expire_alerts(db, timestamp)
        record = db.execute("""SELECT a.id FROM market_alerts a JOIN market_round r
            ON r.id=1 AND r.revision=a.confirmed_round WHERE a.state='pending'
            AND a.attempted_round<a.confirmed_round ORDER BY a.id LIMIT 1""").fetchone()
        if record is None:
            return None
        db.execute("""UPDATE market_alerts SET state='submitting',claim_at=?,delivery='正在提交'
            WHERE id=?""", (timestamp, record["id"]))
        return record["id"]


def _submit_claim(connect, alert_id, notifier, now_fn):
    # Commit the claim before external delivery. Recheck under a write lock so
    # another refresh cannot invalidate the quote between verification and handoff.
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        timestamp = now_fn().timestamp()
        _expire_alerts(db, timestamp)
        record = db.execute(f"""SELECT a.*,r.revision,{mail_delivery.LATEST_ALERT_FIELDS}
            FROM market_alerts a JOIN market_round r ON r.id=1 LEFT JOIN email_delivery e ON e.alert_id=a.id
            {mail_delivery.ALERT_TITLE_JOINS}
            WHERE a.id=? AND a.state='submitting'""", (alert_id,)).fetchone()
        if record is None:
            return False
        if not mail_delivery.alerts_16688_enabled(db) and mail_delivery.is_16688_alert(record):
            _cancel_alert(db, record["id"], mail_delivery.PLATFORM_16688_DISABLED)
            return False
        reason = product_filter.alert_exclusion(db, record)
        if reason:
            _cancel_alert(db, record["id"], reason)
            return False
        if record["confirmed_round"] != record["revision"]:
            db.execute("""UPDATE market_alerts SET state='pending',claim_at=NULL,delivery='等待再次核实'
                WHERE id=?""", (alert_id,))
            return False

        attempt = record["attempts"] + 1
        try:
            accepted, detail = notifier(_alert_payload(record))
            detail = " ".join(str(detail or "").split())[:200]
            if accepted:
                state, delivery = "complete", detail or "已提交 Windows"
            elif attempt < MAX_ATTEMPTS:
                state, delivery = "pending", detail or "系统未接受提醒"
                delivery += " · 等待再次核实"
            else:
                state, delivery = "closed", detail or "系统未接受提醒"
        except Exception:
            accepted, state, delivery = False, "closed", "提交结果不明"
        db.execute("""UPDATE market_alerts SET state=?,delivery=?,claim_at=NULL,attempts=?,
            attempted_round=? WHERE id=?""", (state, delivery, attempt, record["confirmed_round"], alert_id))
        return bool(accepted)


def deliver_pending(connect, notifier, now_fn):
    """Submit current alerts once per completed, confirmed round."""
    if notifier is None:
        return 0
    delivered = 0
    while (alert_id := _claim_pending(connect, now_fn().timestamp())) is not None:
        delivered += int(_submit_claim(connect, alert_id, notifier, now_fn))
    return delivered
