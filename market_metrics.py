"""Persist price minima and confirmed low-price notifications."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation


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
    db.execute("""CREATE TABLE IF NOT EXISTS market_alert_state(
        product_key TEXT PRIMARY KEY, in_stock INTEGER NOT NULL, price TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_alerts(
        id INTEGER PRIMARY KEY, product_key TEXT NOT NULL, tier INTEGER NOT NULL, price TEXT NOT NULL,
        title TEXT NOT NULL, shop TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL,
        reason TEXT NOT NULL, event_at REAL NOT NULL, expires_at REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', delivery TEXT NOT NULL DEFAULT '待提交',
        confirmed_round INTEGER NOT NULL, claim_at REAL,
        attempts INTEGER NOT NULL DEFAULT 0, attempted_round INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS market_alert_time ON market_alerts(event_at)")
    db.execute("CREATE INDEX IF NOT EXISTS market_alert_ready ON market_alerts(state,confirmed_round,id)")
    db.execute("""CREATE INDEX IF NOT EXISTS market_alert_product ON market_alerts(product_key)
        WHERE state IN ('pending','submitting')""")


def _amount(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount.quantize(Decimal(".01"))
    except (InvalidOperation, ValueError):
        pass
    return None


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


def _record_available(db, row, total, revision, timestamp, expiry):
    key = row["key"]
    price = format(total, ".2f")
    previous = db.execute("SELECT in_stock,price FROM market_alert_state WHERE product_key=?", (key,)).fetchone()
    db.execute("""INSERT INTO market_alert_state VALUES(?,1,?)
        ON CONFLICT(product_key) DO UPDATE SET in_stock=1,price=excluded.price""", (key, price))

    if total >= PRICE_LIMIT:
        _invalidate(db, key, "现价已达到 ¥15")
        return

    db.execute("""UPDATE market_alerts SET state='closed',delivery='现价已变动'
        WHERE product_key=? AND state IN ('pending','submitting') AND price<>?""", (key, price))
    db.execute("""UPDATE market_alerts SET confirmed_round=?,expires_at=MIN(expires_at,?),
        title=?,shop=?,source=?,url=?
        WHERE product_key=? AND state IN ('pending','submitting') AND price=?""",
        (revision, expiry, *_metadata(row), key, price))

    if previous is None:
        reason = "首次低于 ¥15"
    elif not previous["in_stock"]:
        reason = "补货"
    elif Decimal(previous["price"]) >= PRICE_LIMIT:
        reason = "降至 ¥15 以下"
    elif total < Decimal(previous["price"]):
        reason = "降价"
    else:
        return
    db.execute("""INSERT INTO market_alerts
        (product_key,tier,price,title,shop,source,url,reason,event_at,expires_at,confirmed_round)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (key, row["tier"], price, *_metadata(row), reason, timestamp, expiry, revision))


def _minimum_bucket(db, timestamp):
    start = int(timestamp) // REFRESH_SECONDS * REFRESH_SECONDS
    # After an upgrade, the first five-minute interval can contain legacy points.
    # Place the new point after that history so it cannot replace an older minimum.
    previous = db.execute("""SELECT MAX(bucket) FROM market_minimums
        WHERE cadence_seconds=? AND bucket>=? AND bucket<?""",
        (LEGACY_BUCKET_SECONDS, start, start + REFRESH_SECONDS)).fetchone()[0]
    return start if previous is None else previous + 1


def finish_round(db, rows, now):
    """Record one completed refresh in the caller's database transaction."""
    timestamp = now.timestamp()
    updated = db.execute("""UPDATE market_round SET revision=revision+1,observed_at=?
        WHERE id=1 AND (observed_at IS NULL OR observed_at<=?)""", (timestamp, timestamp)).rowcount
    if not updated:
        return
    revision = db.execute("SELECT revision FROM market_round WHERE id=1").fetchone()[0]
    bucket = _minimum_bucket(db, timestamp)
    cutoff = timestamp - HISTORY_SECONDS
    db.execute("DELETE FROM market_minimums WHERE observed_at<?", (cutoff,))
    db.execute("DELETE FROM market_alerts WHERE event_at<?", (cutoff,))
    _expire_alerts(db, timestamp)

    minimums = {}
    for row in rows:
        key = row["key"]
        deadline = row.get("deadline")
        expires_at = min(timestamp + ALERT_SECONDS, deadline.timestamp()) if deadline else timestamp + ALERT_SECONDS
        if row["stock"] is False:
            db.execute("""INSERT INTO market_alert_state VALUES(?,0,NULL)
                ON CONFLICT(product_key) DO UPDATE SET in_stock=0""", (key,))
            _invalidate(db, key, "已核实缺货")
            continue
        if expires_at <= timestamp:
            _invalidate(db, key, "商品已到期")
            continue
        if row["stock"] is not True:
            continue
        total = _amount(row["total_price"])
        if total is None:
            continue

        qualifier = row.get("qualifier") or ""
        eligible = row["eligible"] and not qualifier
        if eligible:
            _record_available(db, row, total, revision, timestamp, expires_at)
        if row.get("total_eligible", eligible):
            candidates = [("total", total, qualifier)]
        else:
            candidates = []
        if eligible and (hourly := _amount(row["hourly_price"])) is not None:
            candidates.append(("hourly", hourly, ""))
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
                (tier,metric,bucket,value,title,shop,source,url,observed_at,qualifier,cadence_seconds)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (tier, metric, bucket, format(rank[0], ".2f"), *_metadata(row), timestamp, qualifier, REFRESH_SECONDS))


def trend(db, tier, metric, now):
    """Return observed minima. A bucket without a valid observation is absent."""
    if tier not in (1, 2, 3) or metric not in ("total", "hourly"):
        raise ValueError("请选择有效的车次和价格类型")
    cutoff = now.timestamp() - HISTORY_SECONDS
    records = db.execute("""SELECT bucket,value,title,shop,source,url,observed_at,qualifier,cadence_seconds
        FROM market_minimums WHERE tier=? AND metric=? AND observed_at>=? ORDER BY bucket""",
        (tier, metric, cutoff))
    points = []
    for record in records:
        point = dict(record)
        point["checked_at"] = _beijing_text(point.pop("observed_at"))
        points.append(point)
    return points


def _alert_payload(record):
    alert = {name: record[name] for name in ("id", "tier", "price", "title", "shop", "source", "url", "reason", "delivery")}
    alert["checked_at"] = _beijing_text(record["event_at"])
    alert["expires_at"] = datetime.fromtimestamp(record["expires_at"], BEIJING).isoformat()
    return alert


def alerts(db, tier, now):
    timestamp = now.timestamp()
    records = db.execute("""SELECT a.*,r.revision FROM market_alerts a JOIN market_round r ON r.id=1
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
        record = db.execute("""SELECT a.*,r.revision FROM market_alerts a JOIN market_round r ON r.id=1
            WHERE a.id=? AND a.state='submitting'""", (alert_id,)).fetchone()
        if record is None:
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
