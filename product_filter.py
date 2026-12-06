"""Shared manual and automatic product exclusion rules."""

import json
from datetime import datetime, timedelta, timezone

from catalog_rules import PLUS_TIER, is_non_plus_listing, is_verification_service
from shop_catalog import product_key


BEIJING = timezone(timedelta(hours=8))
VISIBLE_OFFER = """o.tier IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM blocked_products b
    WHERE b.product=o.normalized_product AND b.variant IN ('',o.variant)
)"""
CURRENT_OFFER = VISIBLE_OFFER + """ AND NOT EXISTS (
    SELECT 1 FROM original_verification_services v
    WHERE v.product=o.normalized_product AND v.variant=o.variant
)"""
VERIFICATION_REASON = "原店商品为短信验证码或接码服务"


def init_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS blocked_products(
        product TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '', tier INTEGER,
        title TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
        shop TEXT NOT NULL DEFAULT '', blocked_at TEXT NOT NULL,
        PRIMARY KEY(product,variant))""")
    db.execute("""CREATE TABLE IF NOT EXISTS original_verification_services(
        product TEXT NOT NULL, variant TEXT NOT NULL, observed_at REAL NOT NULL,
        PRIMARY KEY(product,variant))""")


def key_for(row):
    row = row if isinstance(row, dict) else dict(row)
    identity = row.get("product_key") or row.get("key")
    if isinstance(identity, str):
        try:
            identity = json.loads(identity)
        except ValueError:
            identity = None
    if isinstance(identity, (tuple, list)) and len(identity) >= 2 and identity[0]:
        return product_key(str(identity[0])), str(identity[1] or "")
    key = row.get("normalized_product") or product_key(str(row.get("url") or ""))
    return key, str(row.get("variant") or "")


def blocked_keys(db):
    return {(row["product"], row["variant"]) for row in
            db.execute("SELECT product,variant FROM blocked_products")}


def is_blocked(blocked, row):
    if not blocked:
        return False
    product, variant = key_for(row)
    return bool(product and ((product, variant) in blocked or (product, "") in blocked))


def automatic_exclusion(row):
    row = row if isinstance(row, dict) else dict(row)
    titles = [row.get(field) for field in
              ("title", "inventory_title", "quoted_title") if row.get(field)]
    if any(is_verification_service(title) for title in titles):
        return "短信验证码或接码服务"
    if row.get("tier") == PLUS_TIER and any(is_non_plus_listing(title) for title in titles):
        return "Plus 辅助服务或非成品商品"
    return ""


def alert_exclusion(db, row, *, blocked=None):
    if blocked is None:
        blocked = blocked_keys(db)
    if is_blocked(blocked, row):
        return "商品已手动拉黑"
    if original_verification_service(db, *key_for(row)):
        return VERIFICATION_REASON
    return automatic_exclusion(row)


def original_verification_service(db, product, variant):
    return db.execute("SELECT 1 FROM original_verification_services WHERE product=? AND variant=?",
                      (product, variant)).fetchone() is not None


def original_verification_keys(db):
    return {tuple(row) for row in db.execute("SELECT product,variant FROM original_verification_services")}


def record_original_classification(db, product, variant, observed_at, *, verification):
    if verification:
        return db.execute("""INSERT INTO original_verification_services(product,variant,observed_at) VALUES(?,?,?)
            ON CONFLICT(product,variant) DO UPDATE SET observed_at=excluded.observed_at
            WHERE excluded.observed_at>original_verification_services.observed_at""",
            (product, variant, observed_at)).rowcount
    return db.execute("DELETE FROM original_verification_services WHERE product=? AND variant=? AND observed_at<=?",
                      (product, variant, observed_at)).rowcount


def blocked_rows(db):
    return [dict(row) for row in db.execute(
        "SELECT product,variant,tier,title,url,shop,blocked_at FROM blocked_products "
        "ORDER BY blocked_at DESC,product,variant")]


def set_blocked(db, row, blocked=True):
    row = row if isinstance(row, dict) else dict(row)
    url = str(row.get("url") or "")
    product, variant = product_key(url), str(row.get("variant") or "")
    if not product:
        raise ValueError("商品链接无法规范化")
    if blocked:
        stamp = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("""INSERT INTO blocked_products(product,variant,tier,title,url,shop,blocked_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(product,variant) DO UPDATE SET tier=excluded.tier,title=excluded.title,
            url=excluded.url,shop=excluded.shop,blocked_at=excluded.blocked_at""",
                   (product, variant, row.get("tier"), str(row.get("title") or ""),
                    url, str(row.get("shop") or ""), stamp))
    else:
        db.execute("DELETE FROM blocked_products WHERE product=? AND variant=?", (product, variant))
    return blocked_rows(db)
