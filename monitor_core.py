"""Persist source-specific observations for a local desktop monitor."""
import json
import sqlite3
import threading
import mail_delivery
import time
import unicodedata
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from catalog_rules import is_verification_service, pricing_window, tier_for
import market_metrics
import product_filter
from portable_shops import PortableShops
from price_source import fetch_priceai
from pricememo_source import fetch_pricememo
from public_fetch import LDXP_LIMITED_INTERVAL, LDXP_REQUEST_INTERVAL, PublicFetch, platform_host, public_url
from shop_catalog import (
    ChainPageSizeRejected, PLATFORM_16688, PLATFORM_LDXP, PLATFORM_SHOP_API, confirm_product, discover_shop,
    BASE_16688, is_16688_offer, product_key,
)
from shop_import import canonical_shop, saved_merchants


PRICEAI = "PriceAI"
PRICEMEMO = "PriceMemo"
AGGREGATORS = (PRICEAI, PRICEMEMO)
STORE = "店铺"
PORTABLE = "常用清单"
BEIJING = timezone(timedelta(hours=8))
SCAN_WORKERS = 6
DEFAULT_SCAN_MINUTES = 30
MAX_SCAN_MINUTES = 24 * 60
HOST_16688 = urlsplit(BASE_16688).hostname
VISIBLE_PLATFORM = """(o.is_16688=0 OR EXISTS (
    SELECT 1 FROM platform_options WHERE host=? AND enabled=1))"""
LDXP_RECOVERY_SECONDS = 24 * 60 * 60
# Kept for compatibility with older local QA imports. The current scheduler
# does not use a wall-clock cutoff and completes the enabled-shop queue.
ROUND_BUDGET_SECONDS = 240
STARTER_SHOPS = (
    ("诺亚的AI小铺", "https://www.16688.com.cn/shop/S461375"),
    ("牟利ai", "https://wzyp.cn/shop/2VWX76A4"),
    ("珠世AI", "https://www.16688.com.cn/shop/S265669"),
    ("爱搜 AISO", "https://www.16688.com.cn/shop/S440585"),
    ("玉米的AI小铺", "https://www.16688.com.cn/shop/S839885"),
    ("gmd", "https://www.16688.com.cn/shop/S500101"),
    ("👑XAI店铺（全品类✨超市）🔥", "https://www.16688.com.cn/shop/S209643"),
)


def short_message(error):
    return " ".join(str(error).split())[:500]


def price_string(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number <= 1_000_000_000:
            return format(number.quantize(Decimal(".01")), "f")
    except (InvalidOperation, ValueError):
        pass
    return ""


def movement(old, price, currency):
    if old is None:
        return "首次记录"
    if old["currency"] != currency or not (price and old["price"]):
        return ""
    delta = Decimal(price) - Decimal(old["price"])
    return ("涨 " if delta > 0 else "降 ") + format(abs(delta), ".2f") if delta else "持平"


def amounts(price, minimum, hours):
    if not price:
        return "", ""
    total = Decimal(price) * Decimal(str(minimum or 1))
    hourly = ""
    if hours and hours > 0:
        hourly = format((total / Decimal(str(hours))).quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f")
    return format(total, ".2f"), hourly


def _observed_changed(previous_total, previous_currency, previous_stock, total, currency, stock):
    if previous_stock in (0, 1) and stock in (0, 1) and previous_stock != stock:
        return True
    if not (previous_total and total and previous_currency and currency):
        return False
    if previous_currency.upper() != currency.upper():
        return False
    try:
        old, current = Decimal(previous_total), Decimal(total)
    except (InvalidOperation, TypeError, ValueError):
        return False
    return old.is_finite() and current.is_finite() and old != current


def identity(row):
    return (product_key(row["url"]), str(row.get("variant") or ""), row["tier"])


def same_title(left, right):
    def normalize(text):
        return "".join(unicodedata.normalize("NFKC", text).split()).casefold()
    return normalize(left) == normalize(right)


def catalogue_host(url):
    return platform_host(urlsplit(url).hostname)


class Monitor:
    def __init__(self, folder, fetch=None, starter_shops=STARTER_SHOPS, notifier=None, clock=None, shop_list=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.db = self.folder / "monitor.sqlite3"
        self.latch = threading.Lock()
        self._closed = threading.Event()
        self._mail_guard = threading.Lock()
        self._mail_worker = None
        self._mail_again = False
        self._active_quote_revision = None
        self.fetch = fetch or PublicFetch(self.cooldown, self.delay_host, self.interval_for,
                                         allow_url=self._platform_allows_url)
        self.clock = clock or (lambda: datetime.now(BEIJING))
        self.notifier = notifier
        self.portable = PortableShops(shop_list)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS shops(
                    url TEXT PRIMARY KEY, name TEXT NOT NULL, enabled INTEGER NOT NULL,
                    origin TEXT NOT NULL, seed TEXT NOT NULL, last_visit INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS sources(
                    scope TEXT PRIMARY KEY, name TEXT, message TEXT, checked_at TEXT);
                CREATE TABLE IF NOT EXISTS cooldown(host TEXT PRIMARY KEY, until REAL);
                CREATE TABLE IF NOT EXISTS platform_state(
                    host TEXT PRIMARY KEY, limited INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS platform_options(
                    host TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                    switch_revision INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS offers(
                    id INTEGER PRIMARY KEY, scope TEXT, url TEXT, variant TEXT, tier INTEGER,
                    title TEXT, price TEXT, currency TEXT, stock INTEGER, shop TEXT, source TEXT,
                    checked_at TEXT, source_time TEXT, listed_at TEXT, source_stale INTEGER,
                    seen INTEGER, change TEXT, min_qty REAL DEFAULT 1,
                    product_updated_at TEXT, observed_change_at TEXT,
                    normalized_product TEXT, is_16688 INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(scope,url,variant,tier));
                CREATE TABLE IF NOT EXISTS samples(
                    offer_id INTEGER, checked_at TEXT, price TEXT, currency TEXT, stock INTEGER,
                    total_price TEXT, hourly_price TEXT, product_updated_at TEXT, observed_change_at TEXT,
                    UNIQUE(offer_id, checked_at));
                CREATE INDEX IF NOT EXISTS by_sample_time ON samples(checked_at);
                CREATE TABLE IF NOT EXISTS last_comparison(
                    offer_id INTEGER PRIMARY KEY, total INTEGER, hourly INTEGER,
                    reason TEXT, hourly_reason TEXT, checked_at TEXT);
                CREATE TABLE IF NOT EXISTS quote_round(
                    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, started_at REAL NOT NULL,
                    completed_at REAL, discarded INTEGER NOT NULL DEFAULT 0, platform_16688_revision INTEGER);
                CREATE TABLE IF NOT EXISTS quote_round_offers(offer_id INTEGER PRIMARY KEY);
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"""CREATE TABLE IF NOT EXISTS scan_schedule(
                id INTEGER PRIMARY KEY CHECK(id=1),
                interval_minutes INTEGER NOT NULL CHECK(typeof(interval_minutes)='integer'
                    AND interval_minutes BETWEEN 1 AND {MAX_SCAN_MINUTES}))""")
            db.execute("INSERT OR IGNORE INTO scan_schedule(id,interval_minutes) VALUES(1,?)",
                       (DEFAULT_SCAN_MINUTES,))
            if "switch_revision" not in {row[1] for row in db.execute("PRAGMA table_info(platform_options)")}:
                db.execute("ALTER TABLE platform_options ADD COLUMN switch_revision INTEGER NOT NULL DEFAULT 0")
            if "platform_16688_revision" not in {row[1] for row in db.execute("PRAGMA table_info(quote_round)")}:
                db.execute("ALTER TABLE quote_round ADD COLUMN platform_16688_revision INTEGER")
            self._init_shop_progress(db)
            offer_columns = {col[1] for col in db.execute("PRAGMA table_info(offers)")}
            if "min_qty" not in offer_columns:
                db.execute("ALTER TABLE offers ADD COLUMN min_qty REAL DEFAULT 1")
            for column in ("product_updated_at", "observed_change_at"):
                if column not in offer_columns:
                    db.execute(f"ALTER TABLE offers ADD COLUMN {column} TEXT")
            if "normalized_product" not in offer_columns:
                db.execute("ALTER TABLE offers ADD COLUMN normalized_product TEXT")
                rows = db.execute("SELECT id,url FROM offers").fetchall()
                db.executemany("UPDATE offers SET normalized_product=? WHERE id=?",
                               ((product_key(row["url"]), row["id"]) for row in rows))
            if "is_16688" not in offer_columns:
                db.execute("ALTER TABLE offers ADD COLUMN is_16688 INTEGER NOT NULL DEFAULT 0")
                rows = db.execute("SELECT id,url,scope FROM offers").fetchall()
                db.executemany("UPDATE offers SET is_16688=1 WHERE id=?",
                               ((r["id"],) for r in rows if is_16688_offer(r)))
            sample_columns = {col[1] for col in db.execute("PRAGMA table_info(samples)")}
            for column in ("total_price", "hourly_price", "product_updated_at", "observed_change_at"):
                if column not in sample_columns:
                    db.execute(f"ALTER TABLE samples ADD COLUMN {column} TEXT")
            if "observed_change_at" not in sample_columns:
                self._recover_observed_changes(db)
            migrated = self._uncategorize_excluded_offers(db)
            product_filter.init_tables(db)
            market_metrics.init_metrics(db)
            self._init_quote_view_version(db)
            added = db.execute("INSERT OR IGNORE INTO platform_options(host,enabled) VALUES(?,0)",
                               (HOST_16688,)).rowcount
            if added:
                self._pause_16688(db)
            if migrated:
                market_metrics.cancel_excluded_alerts(db)
            # An inherited live cooldown is evidence of a platform response
            # limit. Expired historical cooldowns do not slow a fresh install.
            active_limit = any(
                platform_host(host) == "wzyp.cn" and until > self.clock().timestamp()
                for host, until in db.execute("SELECT host,until FROM cooldown")
            )
            if active_limit:
                db.execute("INSERT INTO platform_state(host,limited) VALUES('wzyp.cn',1) "
                           "ON CONFLICT(host) DO UPDATE SET limited=1")
            for name, url in starter_shops:
                db.execute("INSERT OR IGNORE INTO shops(url,name,enabled,origin,seed) VALUES(?,?,1,?,?)",
                           (url, name, "内置店铺", json.dumps({"name": name, "url": url})))
        self._recover_quote_round()

    @staticmethod
    def _uncategorize_excluded_offers(db):
        if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
            return False
        # These rows keep their original IDs and samples. A later, genuine
        # offer at the same URL and variant gets its own history.
        rows = db.execute("SELECT id,tier,title FROM offers WHERE tier IS NOT NULL").fetchall()
        db.executemany("UPDATE offers SET tier=NULL,seen=0 WHERE id=?",
                       ((row["id"],) for row in rows if product_filter.automatic_exclusion(row)))
        db.execute("PRAGMA user_version=2")
        return True

    @staticmethod
    def _recover_observed_changes(db):
        # Prior samples can establish a local change, but cannot establish the shop's edit time.
        db.create_function("offer_changed", 6, _observed_changed, deterministic=True)
        db.execute("""WITH observations AS (
            SELECT offer_id, checked_at, total_price, currency, stock,
                LAG(total_price) OVER adjacent AS previous_total,
                LAG(currency) OVER adjacent AS previous_currency,
                LAG(stock) OVER adjacent AS previous_stock
            FROM samples WINDOW adjacent AS (PARTITION BY offer_id ORDER BY checked_at)
        ), changes AS (
            SELECT offer_id, checked_at FROM observations WHERE
                offer_changed(previous_total,previous_currency,previous_stock,total_price,currency,stock)
        ) UPDATE samples SET observed_change_at=checked_at
            WHERE (offer_id,checked_at) IN (SELECT offer_id,checked_at FROM changes)""")
        db.execute("""WITH latest AS (
            SELECT offer_id, MAX(observed_change_at) AS stamp FROM samples
            WHERE observed_change_at IS NOT NULL GROUP BY offer_id
        ) UPDATE offers SET observed_change_at=latest.stamp FROM latest WHERE offers.id=latest.offer_id""")

    def _recover_quote_round(self):
        with self.connect() as db:
            active = db.execute("""SELECT revision FROM quote_round
                WHERE completed_at IS NULL AND discarded=0""").fetchone()
        if active is None:
            return
        # A live scan owns this lock. After a crash, its partial table can be discarded.
        import msvcrt
        with (self.folder / "refresh.lock").open("a+b") as lockfile:
            lockfile.seek(0)
            try:
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return
            self._abort_quote_round(active["revision"])

    def _begin_quote_round(self):
        with self.connect() as db:
            db.execute("""INSERT INTO quote_round(id,revision,started_at,platform_16688_revision)
                VALUES(1,1,?,(SELECT switch_revision FROM platform_options WHERE host=? AND enabled=1))
                ON CONFLICT(id) DO UPDATE SET revision=revision+1,started_at=excluded.started_at,
                completed_at=NULL,discarded=0,platform_16688_revision=excluded.platform_16688_revision""",
                (self.clock().timestamp(), HOST_16688))
            db.execute("DELETE FROM quote_round_offers")
            return db.execute("SELECT revision FROM quote_round WHERE id=1").fetchone()[0]

    @staticmethod
    def _finish_quote_round(db, revision, now):
        db.execute("""UPDATE quote_round SET completed_at=?
            WHERE revision=? AND completed_at IS NULL AND discarded=0""", (now.timestamp(), revision))

    def _abort_quote_round(self, revision):
        with self.connect() as db:
            changed = db.execute("""UPDATE quote_round SET discarded=1
                WHERE revision=? AND completed_at IS NULL AND discarded=0""", (revision,)).rowcount
            if changed:
                db.execute("DELETE FROM quote_round_offers")

    @staticmethod
    def _init_shop_progress(db):
        columns = {row[1] for row in db.execute("PRAGMA table_info(portable_shop_progress)")}
        if columns:
            if "ldxp_page_limit" not in columns:
                db.execute("ALTER TABLE portable_shop_progress ADD COLUMN ldxp_page_limit INTEGER")
            return
        # The previous catalogue used page 2 to mean either continuation or a completed scan.
        shops = db.execute("""SELECT s.url,s.seed,s.enabled,r.message,
            EXISTS(SELECT 1 FROM offers WHERE scope=s.url)
            FROM shops s LEFT JOIN sources r ON r.scope=s.url""").fetchall()
        for url, data, enabled, message, has_offers in shops:
            host = urlsplit(url).hostname
            if host not in PLATFORM_LDXP:
                continue
            seed = json.loads(data)
            if seed.get("next_page") == 2:
                seed["next_page"] = 1
                db.execute("UPDATE shops SET seed=? WHERE url=?", (json.dumps(seed), url))
            # Old rounds applied a visit even when the client skipped the request.
            if enabled and not has_offers and (message or "").startswith(f"读取失败 · {host} 暂停请求至 "):
                db.execute("UPDATE shops SET last_visit=0 WHERE url=?", (url,))
        db.execute("""CREATE TABLE portable_shop_progress(
            url TEXT PRIMARY KEY, last_visit INTEGER NOT NULL, next_page INTEGER, next_page_size INTEGER,
            ldxp_page_limit INTEGER)""")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def scan_interval_minutes(self, db=None):
        if db is None:
            with self.connect() as connection:
                return self.scan_interval_minutes(connection)
        return db.execute("SELECT interval_minutes FROM scan_schedule WHERE id=1").fetchone()[0]

    def set_scan_interval_minutes(self, value):
        if isinstance(value, str) and value.strip().isdecimal():
            try:
                value = int(value.strip())
            except ValueError:
                pass
        if type(value) is not int or not 1 <= value <= MAX_SCAN_MINUTES:
            raise ValueError(f"扫描间隔请输入 1 到 {MAX_SCAN_MINUTES} 之间的整数分钟。")
        with self.connect() as db:
            db.execute("UPDATE scan_schedule SET interval_minutes=? WHERE id=1", (value,))
        return value

    def platform_16688_enabled(self, db=None, *, quote_revision=None):
        if db is None:
            with self.connect() as connection:
                return self.platform_16688_enabled(connection, quote_revision=quote_revision)
        if quote_revision is None:
            return db.execute("SELECT 1 FROM platform_options WHERE host=? AND enabled=1",
                              (HOST_16688,)).fetchone() is not None
        # A re-enabled platform may resume at the start of the next round.
        return db.execute("""SELECT 1 FROM platform_options p JOIN quote_round q
            ON p.switch_revision=q.platform_16688_revision WHERE p.host=? AND p.enabled=1
            AND q.id=1 AND q.revision=? AND q.completed_at IS NULL AND q.discarded=0""",
            (HOST_16688, quote_revision)).fetchone() is not None

    @staticmethod
    def _pause_16688(db):
        db.execute("DELETE FROM quote_round_offers WHERE offer_id IN (SELECT id FROM offers WHERE is_16688=1)")
        db.execute("UPDATE offers SET seen=0 WHERE is_16688=1 AND seen=1")
        market_metrics.cancel_16688_alerts(db)

    def set_platform_16688_enabled(self, enabled):
        enabled = bool(enabled)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.platform_16688_enabled(db) != enabled:
                db.execute("""UPDATE platform_options SET enabled=?,switch_revision=switch_revision+1
                    WHERE host=?""", (int(enabled), HOST_16688))
                if not enabled:
                    self._pause_16688(db)

    def cooldown(self, host):
        with self.connect() as db:
            return self._cooldown_until(db, host)

    @staticmethod
    def _cooldown_until(db, host):
        group = platform_host(host)
        known_hosts = PLATFORM_SHOP_API | PLATFORM_16688
        names = tuple(name for name in known_hosts if platform_host(name) == group) or (group,)
        placeholders = ",".join("?" for _ in names)
        until, = db.execute(f"SELECT max(until) FROM cooldown WHERE host IN ({placeholders})", names).fetchone()
        return until or 0

    def delay_host(self, host, until):
        host = platform_host(host)
        with self.connect() as db:
            db.execute("INSERT INTO cooldown VALUES (?,?) ON CONFLICT(host) DO UPDATE SET until=max(until,excluded.until)",
                       (host, until))
            if host == "wzyp.cn" and until > self.clock().timestamp():
                db.execute("INSERT INTO platform_state(host,limited) VALUES(?,1) "
                           "ON CONFLICT(host) DO UPDATE SET limited=1", (host,))

    def interval_for(self, host):
        if platform_host(host) != "wzyp.cn":
            return LDXP_REQUEST_INTERVAL
        with self.connect() as db:
            limited = db.execute("SELECT limited FROM platform_state WHERE host='wzyp.cn'").fetchone()
        return LDXP_LIMITED_INTERVAL if limited and limited[0] else LDXP_REQUEST_INTERVAL

    def _all_shops(self):
        configured = self.portable.get()
        with self.connect() as db:
            stored = {r["url"]: dict(r) for r in db.execute("SELECT * FROM shops")}
            if configured:
                progress = db.execute("""SELECT url,last_visit,next_page,next_page_size,ldxp_page_limit
                    FROM portable_shop_progress""")
                for url, visit, page, size, ceiling in progress:
                    if shop := configured.get(url):
                        shop["last_visit"] = visit
                        if page is not None:
                            shop["seed"].update(next_page=page, next_page_size=size)
                        if ceiling is not None:
                            shop["seed"]["ldxp_page_limit"] = ceiling
        for r in stored.values():
            r["seed"] = json.loads(r["seed"])
        stored.update(configured)
        return stored

    def _visit_shop(self, shop, visit):
        """Remember real attempts across rounds and desktop restarts."""
        with self.connect() as db:
            if shop["origin"] == PORTABLE:
                db.execute("""INSERT INTO portable_shop_progress(url,last_visit) VALUES(?,?)
                    ON CONFLICT(url) DO UPDATE SET last_visit=excluded.last_visit""", (shop["url"], visit))
            else:
                db.execute("UPDATE shops SET last_visit=? WHERE url=?", (visit, shop["url"]))

    def shops(self):
        ordered = sorted(self._all_shops().values(), key=lambda r: (not r["enabled"],r["name"]))
        enabled = self.platform_16688_enabled()
        return [dict(url=r["url"], name=r["name"], enabled=r["enabled"], origin=r["origin"],
                     platform_paused=not enabled and (is_16688_offer(r) or is_16688_offer(r["seed"])))
                for r in ordered]

    def set_shop(self, name, url, enabled=True):
        url = public_url(url)
        url = canonical_shop(url) or url.rstrip("/")
        name = str(name).strip() or urlsplit(url).hostname
        if url in self.portable.get():
            self.toggle_shop(url, enabled)
            return
        with self.connect() as db:
            old = db.execute("SELECT seed,enabled FROM shops WHERE url=?", (url,)).fetchone()
            if old and old["enabled"] != int(enabled):
                db.execute("UPDATE offers SET seen=0 WHERE scope=?", (url,))
            seed = json.loads(old[0]) if old else {}
            seed.update(url=url, name=name)
            db.execute("""INSERT INTO shops(url,name,enabled,origin,seed) VALUES(?,?,?,'手动添加',?)
                ON CONFLICT(url) DO UPDATE SET name=excluded.name,enabled=excluded.enabled,
                seed=excluded.seed, origin=excluded.origin,last_visit=0""", (url, name, int(enabled), json.dumps(seed)))

    def toggle_shop(self, url, enabled):
        configured = self.portable.get().get(url)
        if configured:
            if self.portable.toggle(url, enabled) and configured["enabled"] != enabled:
                with self.connect() as db:
                    db.execute("DELETE FROM portable_shop_progress WHERE url=?", (url,))
                    db.execute("UPDATE offers SET seen=0 WHERE scope=?", (url,))
            return
        with self.connect() as db:
            db.execute("UPDATE shops SET enabled=?,last_visit=0 WHERE url=?", (int(enabled), url))
            db.execute("UPDATE offers SET seen=0 WHERE scope=?", (url,))

    def _seed(self, db, seed, source=PRICEAI):
        address = public_url(seed["url"])
        url = canonical_shop(address) or address.rstrip("/")
        name = seed.get("name") or urlsplit(url).hostname
        previous = db.execute("SELECT name,origin,seed FROM shops WHERE url=?", (url,)).fetchone()
        if previous and source == PRICEMEMO:
            # Directory discovery must not replace a saved merchant ID or paging state.
            return
        combined = json.loads(previous["seed"]) if previous else {}
        if previous and previous["origin"] == "手动添加":
            name = previous["name"]
        combined.update({k: v for k, v in seed.items() if v})
        combined.update(name=name, url=url)
        db.execute("""INSERT INTO shops(url,name,enabled,origin,seed) VALUES(?,?,1,?,?)
            ON CONFLICT(url) DO UPDATE SET name=excluded.name,seed=excluded.seed""",
                   (url, name, f"{source} 发现", json.dumps(combined, ensure_ascii=False)))

    def import_shops(self, file_path):
        entries = saved_merchants(file_path)
        with self.connect() as db:
            return db.executemany("""INSERT OR IGNORE INTO shops(url,name,enabled,origin,seed)
                VALUES(?,?,1,'网页导入',?)""",
                ((url, name, json.dumps({"name": name, "url": url}, ensure_ascii=False))
                 for url, name in entries.items())).rowcount

    def statuses(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT name,message,checked_at FROM sources ORDER BY checked_at DESC,name")]

    def _record(self, scope, name, rows, notes, seeds=(), failed=False, next_page=None, next_page_size=None,
                observed=None, supplement=False, portable=False, quote_revision=None, sampled_at=None,
                ldxp_page_limit=None):
        sampled = (sampled_at or self.clock()).astimezone(BEIJING)
        moment = sampled.replace(microsecond=0)
        checked = moment.strftime("%Y-%m-%d %H:%M:%S")
        source = scope if scope in AGGREGATORS else STORE
        count = 0
        new_exclusions = 0
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            round_active = quote_revision is not None
            if round_active:
                if db.execute("""SELECT 1 FROM quote_round
                    WHERE revision=? AND completed_at IS NULL AND discarded=0""", (quote_revision,)).fetchone() is None:
                    return "已跳过结束轮次的报价"
            allow_16688 = self.platform_16688_enabled(db, quote_revision=quote_revision)
            scope_16688 = is_16688_offer({"scope": scope})
            if scope_16688 and not allow_16688:
                return "16688 采样已关闭"
            if not supplement:
                db.execute("UPDATE offers SET seen=0 WHERE scope=?", (scope,))
                if round_active:
                    db.execute("""DELETE FROM quote_round_offers WHERE offer_id IN
                        (SELECT id FROM offers WHERE scope=?)""", (scope,))
            for seed in seeds:
                try:
                    self._seed(db, seed, source if source in AGGREGATORS else PRICEAI)
                except (ValueError, KeyError):
                    continue
            excluded = product_filter.original_verification_keys(db)
            for row in rows:
                is_16688 = scope_16688 or is_16688_offer(row)
                if is_16688 and not allow_16688:
                    continue
                title = str(row.get("title") or "").strip()
                tier = tier_for(title, row.get("context") or "")
                original = source == STORE and not failed and not row.get("source_stale")
                verification = original and not tier and is_verification_service(title)
                if not tier and not verification:
                    continue
                try:
                    address = row.get("url") or ""
                    url = public_url(address)
                    if fragment := urlsplit(address).fragment:
                        url += "#" + fragment
                except ValueError:
                    continue
                shop = row.get("shop") or name
                variant = str(row.get("variant") or "")
                product = product_key(url)
                sku = product, variant
                old = db.execute("SELECT * FROM offers WHERE scope=? AND url=? AND variant=? AND tier=?",
                                 (scope, url, variant, tier)).fetchone()
                is_16688 = is_16688 or bool(old and old["is_16688"])
                if is_16688 and not allow_16688:
                    continue
                if original and (verification or sku in excluded):
                    changed = product_filter.record_original_classification(
                        db, product, variant, sampled.timestamp(), verification=verification)
                    if verification:
                        new_exclusions += changed
                        excluded.add(sku)
                    elif changed:
                        excluded.discard(sku)
                if sku in excluded:
                    continue
                stock = row.get("stock")
                stock = int(stock) if type(stock) is bool else None
                price = price_string(row.get("price"))
                currency = str(row.get("currency") or "CNY")
                min_qty = row.get("min_order_quantity") or 1
                source_time = str(row.get("source_time") or "")
                listed_at = str(row.get("listed_at") or "")
                product_updated_at = row.get("product_updated_at") or None
                stale = int(bool(row.get("source_stale")))
                identical_snapshot = (source in AGGREGATORS and source_time and old and
                                      old["source_time"] == source_time and old["stock"] == stock and
                                      old["price"] == price and old["currency"] == currency)
                change = old["change"] if identical_snapshot else movement(old, price, currency)
                sample = not (failed or identical_snapshot or stale or row.get("snapshot_reused"))
                event_at = None
                if sample:
                    _, hours, _ = pricing_window(title, listed_at or None, moment)
                    total, hourly = amounts(price, min_qty, hours)
                    if old:
                        previous = db.execute("""SELECT total_price,currency,stock FROM samples
                            WHERE offer_id=? AND checked_at<? ORDER BY checked_at DESC LIMIT 1""",
                            (old["id"], checked)).fetchone()
                        if previous and _observed_changed(*previous, total, currency, stock):
                            event_at = checked
                observed_change_at = max(event_at or "", old["observed_change_at"] or "") if old else event_at
                db.execute("""INSERT INTO offers(scope,url,variant,tier,title,price,currency,stock,shop,source,
                    checked_at,source_time,listed_at,source_stale,seen,change,min_qty,product_updated_at,
                    observed_change_at,normalized_product,is_16688)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)
                    ON CONFLICT(scope,url,variant,tier) DO UPDATE SET title=excluded.title,price=excluded.price,
                    currency=excluded.currency,stock=excluded.stock,shop=excluded.shop,checked_at=excluded.checked_at,
                    source_time=excluded.source_time,listed_at=excluded.listed_at,source_stale=excluded.source_stale,
                    seen=1,change=excluded.change,min_qty=excluded.min_qty,
                    product_updated_at=excluded.product_updated_at,observed_change_at=excluded.observed_change_at,
                    normalized_product=excluded.normalized_product,is_16688=excluded.is_16688""",
                    (scope, url, variant, tier, title, price, currency, stock, shop, source, checked, source_time,
                     listed_at, stale, change, min_qty, product_updated_at, observed_change_at or None, product,
                     int(is_16688)))
                offer_id = old["id"] if old else db.execute("SELECT last_insert_rowid()").fetchone()[0]
                if round_active and sample:
                    db.execute("INSERT OR IGNORE INTO quote_round_offers VALUES(?)", (offer_id,))
                if observed is not None and not stale:
                    observed.append(dict(row, id=offer_id, tier=tier, url=url, variant=variant, title=title, shop=shop,
                                         source=source, scope=scope, price=price, currency=currency,
                                         stock=None if stock is None else bool(stock), min_qty=min_qty,
                                         is_16688=is_16688))
                if sample:
                    db.execute("""INSERT OR REPLACE INTO samples(offer_id,checked_at,price,currency,stock,
                        total_price,hourly_price,product_updated_at,observed_change_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                               (offer_id, checked, price, currency, stock, total, hourly, product_updated_at, event_at))
                count += 1
            if new_exclusions:
                market_metrics.cancel_excluded_alerts(db)
            prefix = "读取失败" if failed else f"读到 {len(rows)} 条商品，头／二／三车及 Plus {count} 条"
            message = " · ".join([prefix] + [short_message(n) for n in notes if n])
            if supplement:
                previous = db.execute("SELECT message FROM sources WHERE scope=?", (scope,)).fetchone()
                message = (previous[0] + " · " if previous else "") + f"另核实 {count} 条商品详情"
            db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?)", (scope, name, message, checked))
            if source == STORE and not supplement and next_page is not None:
                # Only a freshly parsed, nonempty catalogue can restore normal
                # pacing. A concurrent or renewed limit takes precedence.
                if rows and not failed and catalogue_host(scope) == "wzyp.cn":
                    until = self._cooldown_until(db, "wzyp.cn")
                    if until and sampled.timestamp() >= until + LDXP_RECOVERY_SECONDS:
                        db.execute("UPDATE platform_state SET limited=0 WHERE host='wzyp.cn' AND limited=1")
                if portable:
                    db.execute("""UPDATE portable_shop_progress SET next_page=?,next_page_size=?,
                        ldxp_page_limit=COALESCE(?,ldxp_page_limit) WHERE url=?""",
                               (next_page, next_page_size, ldxp_page_limit, scope))
                elif current := db.execute("SELECT seed FROM shops WHERE url=?", (scope,)).fetchone():
                    stored = json.loads(current[0])
                    stored["next_page"] = next_page
                    if next_page_size:
                        stored["next_page_size"] = next_page_size
                    if ldxp_page_limit is not None:
                        stored["ldxp_page_limit"] = ldxp_page_limit
                    db.execute("UPDATE shops SET seed=? WHERE url=?", (json.dumps(stored), scope))
        return message

    def _resolved_shop(self, seed, rows):
        """A platform product link can reveal the same merchant as a stored shop link."""
        old_url = seed["url"]
        urls = {canonical_shop(r.get("shop_url") or "") for r in rows}
        if len(urls) != 1:
            return old_url
        canonical = urls.pop()
        if not canonical or canonical == old_url:
            return old_url
        with self.connect() as db:
            old = db.execute("SELECT * FROM shops WHERE url=?", (old_url,)).fetchone()
            if not old:
                return canonical
            entry = json.loads(old["seed"])
            entry.update(url=canonical, product_url=old_url)
            db.execute("""INSERT OR IGNORE INTO shops(url,name,enabled,origin,seed,last_visit)
                VALUES(?,?,?,?,?,?)""", (canonical, old["name"], old["enabled"], old["origin"],
                                          json.dumps(entry), old["last_visit"]))
            db.execute("DELETE FROM shops WHERE url=?", (old_url,))
            db.execute("DELETE FROM sources WHERE scope=?", (old_url,))
        return canonical

    def _confirm_missing(self, quotes, seeds, scanned_products, observed, fetch, *, quote_revision=None):
        """Confirm ranked items that the current merchant catalogue pages did not contain."""
        shops = self.shops()
        known = {s["url"]: s for s in shops}
        paused = {s["url"] for s in shops if not s["enabled"]}
        by_product = {product_key(s["product_url"]): s for s in seeds if s.get("product_url")}
        by_name = {}
        for shop in shops:
            by_name.setdefault(shop["name"], set()).add(shop["url"])
        extra = {}
        notes = {source: [] for source in AGGREGATORS}
        checked = set(scanned_products)
        attempted = set()
        for q in quotes:
            source = q.get("aggregator", PRICEAI)
            tier = tier_for(q.get("title"), q.get("context"))
            if not tier or q.get("source_stale") or not q.get("url"):
                continue
            key = product_key(q["url"])
            sku = (key, str(q.get("variant") or ""))
            if sku in checked:
                continue
            targets = by_name.get(q.get("shop"), set())
            seed = by_product.get(key, {})
            expected = q.get("shop_url") or seed.get("url") or (next(iter(targets)) if len(targets) == 1 else "")
            if expected in paused or (not expected and targets & paused):
                continue
            from_16688 = (is_16688_offer(q) or is_16688_offer(seed) or is_16688_offer({"url": expected}))
            if from_16688 and not self.platform_16688_enabled(quote_revision=self._active_quote_revision):
                continue
            # A stale title or merchant from one directory must not veto the
            # other directory's match. Never retry an identical lookup.
            lookup = (sku, expected or q.get("source_id"), q.get("title"))
            if lookup in attempted:
                continue
            attempted.add(lookup)
            try:
                row, note = confirm_product(dict(q, shop_url=expected or q.get("shop_url")), fetch)
            except (OSError, ValueError, RuntimeError) as error:
                row, note = None, short_message(error)
            if row is None:
                if note:
                    notes[source].append(f"{q.get('shop') or '商品'}：{note}")
                continue
            if str(row.get("variant") or "") != sku[1]:
                notes[source].append("店铺详情未确认同一规格")
                continue
            checked.add(sku)
            if note and is_verification_service(row["title"]):
                notes[source].append(f"{q.get('shop') or '商品'}：{note}")
            url = row.get("shop_url") or expected
            scope = (canonical_shop(url) or url.rstrip("/")) if url else ""
            # An unlabelled single-product site can still be checked by its full URL.
            scope = scope or row["url"]
            if from_16688:
                row = dict(row, is_16688=True)
            if scope in paused or not self._platform_allows_offer(dict(row, scope=scope)):
                continue
            if scope not in known:
                with self.connect() as db:
                    self._seed(db, {"url": scope, "name": row.get("shop") or q.get("shop"),
                                    "product_url": row["url"]}, source)
            extra.setdefault(scope, []).append(row)
        for scope, rows in extra.items():
            self._record(scope, known.get(scope, {}).get("name") or rows[0].get("shop") or scope,
                         rows, [], observed=observed, supplement=True, quote_revision=quote_revision)
        return notes

    @staticmethod
    def _qualified(observed, now, decisions=None):
        grouped = {}
        if decisions is None:
            decisions = {}
        for r in observed:
            grouped.setdefault(identity(r), {}).setdefault(r["source"], []).append(r)
            reason = "本轮未获原店库存确认" if r["source"] in AGGREGATORS else "同商品已按原店核实结果比价"
            decisions[r["id"]] = (False, False, reason, reason)
        for key, sources in grouped.items():
            stores = sources.get(STORE, [])
            if not stores:
                continue
            confirmed = [r for r in stores if r["stock"] is not None]
            if confirmed:
                stores = confirmed
            direct = stores[0]
            if any((r["stock"], r["price"], r["currency"], r["min_qty"], r["title"]) !=
                   (direct["stock"], direct["price"], direct["currency"], direct["min_qty"], direct["title"])
                   for r in stores[1:]):
                for r in stores:
                    decisions[r["id"]] = (False, False, "原店同规格数据冲突", "原店同规格数据冲突")
                continue
            effective = direct
            aggregates = sources.get(PRICEAI, []) + sources.get(PRICEMEMO, [])
            if not direct["price"]:
                match = next((p for p in aggregates if p["price"] and p["stock"] is True
                              and same_title(direct["title"], p["title"])), None)
                if match:
                    effective = match
            status, hours, deadline = pricing_window(direct["title"], direct.get("listed_at"), now)
            total, hourly = amounts(effective["price"], direct["min_qty"], hours)
            for q in aggregates:
                reason = "同款已采用原店标价" if direct["price"] else "原店未确认同款的有效聚合报价"
                if direct["stock"] is False:
                    reason = "原店已确认缺货"
                decisions[q["id"]] = (False, False, reason, reason)
            if direct["stock"] is not True:
                reason = "原店已确认缺货" if direct["stock"] is False else "原店库存未知"
            elif status == "已到期":
                reason = "商品已到期"
            elif not total:
                reason = "缺少明确的起购总价"
            elif effective["currency"].upper() not in ("CNY", "RMB"):
                reason = "非人民币报价"
            else:
                reason = ""
            total_ok = not reason
            hourly_ok = total_ok and bool(hourly) and not status
            total_reason = reason or ("原店有货，计入总价；到期待核" if status else "原店有货，参与总价比较")
            hourly_reason = (reason or ("参与小时价比较" if hourly_ok else
                                        ("到期待核，无法计算剩余小时" if status else "没有明确可用时长")))
            decisions[effective["id"]] = (total_ok, hourly_ok, total_reason, hourly_reason)
            yield dict(effective, key=json.dumps(key, ensure_ascii=False), stock=direct["stock"],
                       inventory_offer_id=direct["id"],
                       eligible=total_ok and not status, total_eligible=total_ok, qualifier=status if total_ok else "",
                       total_price=total, hourly_price=hourly, deadline=deadline)

    def _queue_catalogues(self, shops, queues, queued):
        allow_16688 = self.platform_16688_enabled(quote_revision=self._active_quote_revision)
        ordered = sorted((s for s in shops.values() if s["enabled"] and s["url"] not in queued),
                         key=lambda s: (s["last_visit"], s["origin"] != PORTABLE, s["url"]))
        for shop in ordered:
            url = shop["url"]
            if not allow_16688 and (is_16688_offer(shop) or is_16688_offer(shop["seed"])):
                continue
            queues.setdefault(catalogue_host(url), deque()).append(shop)
            queued.add(url)

    def _prioritise_productive_shops(self, queues):
        cutoff = (self.clock().astimezone(BEIJING) - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as db:
            productive = db.execute(f"""SELECT o.scope,o.tier,MAX(o.checked_at),COUNT(*)
                FROM offers o JOIN last_comparison c ON c.offer_id=o.id
                WHERE o.source=? AND o.seen=1 AND o.stock=1 AND o.checked_at>=? AND c.total=1
                  AND {product_filter.CURRENT_OFFER} GROUP BY o.scope,o.tier""", (STORE, cutoff)).fetchall()
        stock_by_shop = {}
        checked_times = {}
        for url, tier, stamp, count in productive:
            stock_by_shop.setdefault(url, {})[tier] = count
            checked = datetime.fromisoformat(stamp).replace(tzinfo=BEIJING).timestamp()
            checked_times[url] = max(checked, checked_times.get(url, 0))
        for host, queue in queues.items():
            until = self.cooldown(host)
            # After a pause, shops checked before that limit keep their normal rotation.
            candidates = [shop for shop in queue
                          if shop["url"] in checked_times and checked_times[shop["url"]] >= until]
            uncovered = set().union(*(stock_by_shop[shop["url"]] for shop in candidates))
            promoted = []

            def coverage(shop):
                counts = stock_by_shop[shop["url"]]
                tiers = uncovered.intersection(counts)
                return len(tiers), sum(counts[tier] for tier in tiers), checked_times[shop["url"]]

            while uncovered:
                first = max(candidates, key=coverage)
                uncovered.difference_update(stock_by_shop[first["url"]])
                queue.remove(first)
                promoted.append(first)
            queue.extendleft(reversed(promoted))

    def _shop_enabled(self, shop):
        if (is_16688_offer(shop) or is_16688_offer(shop["seed"])) and not self.platform_16688_enabled(
                quote_revision=self._active_quote_revision):
            return False
        if shop["origin"] == PORTABLE:
            return self.portable.get().get(shop["url"], {}).get("enabled", False)
        with self.connect() as db:
            row = db.execute("SELECT enabled FROM shops WHERE url=?", (shop["url"],)).fetchone()
        return bool(row and row["enabled"])

    def _scan_catalogue(self, seed):
        from_16688 = is_16688_offer(seed)
        if from_16688 and not self.platform_16688_enabled(quote_revision=self._active_quote_revision):
            return [], ["16688 采样已关闭"], self.clock()
        rows, notes = discover_shop(seed, self._fetch_in_round)
        if from_16688:
            rows = [dict(row, is_16688=True) for row in rows]
        return rows, notes, self.clock()

    def _scan_aggregate(self, source):
        if source == PRICEAI:
            read, cache = fetch_priceai, "team-cache.json"
        else:
            read, cache = fetch_pricememo, "pricememo-cache.json"
        quotes, seeds, notes = read(self._fetch_in_round, cache_path=self.folder / cache)
        products_16688 = {product_key(seed["product_url"]) for seed in seeds
                         if seed.get("product_url") and is_16688_offer(seed)}
        if products_16688:
            quotes = [dict(quote, is_16688=True)
                      if quote.get("url") and product_key(quote["url"]) in products_16688 else quote
                      for quote in quotes]
        return [dict(q, aggregator=source) for q in quotes], seeds, list(notes), self.clock()

    def _platform_allows_offer(self, row):
        return not is_16688_offer(row) or self.platform_16688_enabled(quote_revision=self._active_quote_revision)

    def _platform_allows_url(self, url):
        return self._platform_allows_offer({"url": url})

    def _fetch_in_round(self, url, *args, **kwargs):
        if self._closed.is_set():
            raise RuntimeError("窗口已关闭，采样已停止")
        # The built-in transport also checks redirects and delayed requests.
        if getattr(self.fetch, "allow_url", None) != self._platform_allows_url and not self._platform_allows_url(url):
            raise RuntimeError("16688 采样已关闭")
        return self.fetch(url, *args, **kwargs)

    def _scan_details(self, quotes, seeds, scanned_products, revision):
        observed = []
        notes = self._confirm_missing(quotes, seeds, scanned_products, observed, self._fetch_in_round,
                                      quote_revision=revision)
        return notes, observed

    def close(self):
        self._closed.set()

    def _collect_catalogues(self, report, observed, quote_revision):
        shops = self._all_shops()
        queues, queued = {}, set()
        self._queue_catalogues(shops, queues, queued)
        self._prioritise_productive_shops(queues)
        host_order = deque(queues)
        visited, scanned_products = set(), set()
        deferred, host_pauses = {}, {}
        visit = max(time.time_ns() // 1_000_000, max((s["last_visit"] for s in shops.values()), default=0))
        attempted = 0
        aggregates = {}
        seeds = []
        details_by_host = {}
        detail_notes = {}
        native_hosts = PLATFORM_16688 | PLATFORM_SHOP_API

        with ThreadPoolExecutor(max_workers=SCAN_WORKERS, thread_name_prefix="catalogue") as pool:
            snapshots = {pool.submit(self._scan_aggregate, source): source for source in AGGREGATORS}
            running = {}
            confirmations = {}
            busy = set()
            while not self._closed.is_set():
                for _ in range(len(host_order)):
                    if len(busy) + len(snapshots) >= SCAN_WORKERS:
                        break
                    host = host_order.popleft()
                    host_order.append(host)
                    queue = queues[host]
                    if host in busy or not queue:
                        continue
                    until = self.cooldown(host)
                    if until > time.time():
                        deferred.update((shop["url"], host) for shop in queue if shop["url"] not in visited)
                        host_pauses[host] = until
                        queue.clear()
                        continue
                    while queue:
                        shop = queue.popleft()
                        if shop["url"] in visited or not self._shop_enabled(shop):
                            continue
                        visit += 1
                        self._visit_shop(shop, visit)
                        seed = dict(shop["seed"])
                        future = pool.submit(self._scan_catalogue, seed)
                        running[future] = host, shop, seed, visit
                        busy.add(host)
                        break

                # Generic catalogue pages can redirect to another host. Wait
                # for those pages to finish so a redirect cannot cause a second
                # check of an item the catalogue already covered.
                generic_catalogue_pending = (any(queue and host not in native_hosts for host, queue in queues.items())
                                             or any(entry[0] not in native_hosts for entry in running.values()))
                if not snapshots and not generic_catalogue_pending:
                    for host, ranked in list(details_by_host.items()):
                        if len(busy) >= SCAN_WORKERS:
                            break
                        if host in busy or queues.get(host):
                            continue
                        future = pool.submit(self._scan_details, ranked, seeds, scanned_products.copy(), quote_revision)
                        confirmations[future] = host
                        busy.add(host)
                        del details_by_host[host]

                pending = set(running) | confirmations.keys() | snapshots.keys()
                if not pending:
                    break
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                if self._closed.is_set():
                    break
                for snapshot in snapshots.keys() & completed:
                    completed.remove(snapshot)
                    source = snapshots.pop(snapshot)
                    try:
                        quotes, discovered, notes, sampled_at = snapshot.result()
                        configured = self.portable.get()
                        with self.connect() as db:
                            for seed in discovered:
                                try:
                                    if (canonical_shop(seed["url"]) or seed["url"]) not in configured:
                                        self._seed(db, seed, source)
                                except (KeyError, ValueError):
                                    continue
                        seeds.extend(discovered)
                        shops = self._all_shops()
                        known_hosts = set(queues)
                        self._queue_catalogues(shops, queues, queued)
                        host_order.extend(host for host in queues if host not in known_hosts)
                        for quote in quotes:
                            if (url := quote.get("url")) and self._platform_allows_offer(quote):
                                details_by_host.setdefault(catalogue_host(url), []).append(quote)
                        aggregates[source] = quotes, notes, False, sampled_at
                    except Exception as error:
                        aggregates[source] = [], [short_message(error)], True, self.clock()

                for future in completed:
                    if future in confirmations:
                        host = confirmations.pop(future)
                        busy.remove(host)
                        notes, confirmed = future.result()
                        detail_notes[host] = notes
                        observed.extend(confirmed)
                        continue
                    host, shop, seed, started = running.pop(future)
                    busy.remove(host)
                    url = shop["url"]
                    attempted += 1
                    if not self._platform_allows_offer(seed):
                        report(f"已尝试 {attempted}/{len(queued)} 家店铺 · {shop['name']}")
                        continue
                    try:
                        rows, notes, sampled_at = future.result()
                    except ChainPageSizeRejected as error:
                        self._record(url, shop["name"], [], [error], failed=True, quote_revision=quote_revision,
                                     next_page=seed["next_page"], next_page_size=seed["next_page_size"],
                                     ldxp_page_limit=seed["ldxp_page_limit"], portable=shop["origin"] == PORTABLE)
                    except Exception as error:
                        self._record(url, shop["name"], [], [error], failed=True, quote_revision=quote_revision)
                    else:
                        scope = self._resolved_shop(seed, rows)
                        if scope != url:
                            merchant = self._all_shops().get(scope)
                            if merchant and scope not in visited:
                                self._visit_shop(merchant, started)
                                for item in rows:
                                    item["shop"] = merchant["name"]
                        else:
                            merchant = shop
                        if merchant and scope not in visited and self._shop_enabled(merchant):
                            self._record(scope, merchant["name"], rows, notes, next_page=seed.get("next_page"),
                                         next_page_size=seed.get("next_page_size"), observed=observed,
                                         portable=merchant["origin"] == PORTABLE, quote_revision=quote_revision,
                                         sampled_at=sampled_at)
                            scanned_products.update((product_key(row["url"]), str(row.get("variant") or ""))
                                                    for row in rows if row.get("url") and row.get("stock") is not None)
                            visited.add(scope)
                    report(f"已尝试 {attempted}/{len(queued)} 家店铺 · {shop['name']}")

        if self._closed.is_set():
            return None
        deferred = {url: host for url, host in deferred.items() if url not in visited}
        with self.connect() as db:
            db.executemany("""UPDATE offers SET seen=0 WHERE scope=?
                AND id NOT IN (SELECT offer_id FROM quote_round_offers)""", [(url,) for url in deferred])
        for source, (_, notes, _, _) in aggregates.items():
            for host_notes in detail_notes.values():
                notes.extend(host_notes[source])
        for host, until in host_pauses.items():
            count = sum(host == deferred_host for deferred_host in deferred.values())
            if count:
                retry = datetime.fromtimestamp(until, BEIJING).strftime("%m-%d %H:%M")
                for _, notes, _, _ in aggregates.values():
                    notes.append(f"{host} 限流至 {retry}，{count} 家店铺等待复查")
        return aggregates

    def refresh(self, report=lambda _: None):
        if self._closed.is_set() or not self.latch.acquire(blocking=False):
            return
        lockfile = None
        quote_revision = None
        try:
            # The lock is released by Windows even after an abnormal process exit.
            import msvcrt
            lockfile = (self.folder / "refresh.lock").open("a+b")
            lockfile.seek(0)
            try:
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                report("另一个窗口正在采样，本轮跳过")
                return
            quote_revision = self._begin_quote_round()
            self._active_quote_revision = quote_revision
            report("本轮开始 · 正在并行读取店铺、PriceAI 和 PriceMemo")
            observed = []
            result = self._collect_catalogues(report, observed, quote_revision)
            if self._closed.is_set():
                self._abort_quote_round(quote_revision)
                return
            catalog = {identity(r): r for r in observed}
            for source in AGGREGATORS:
                quotes, notes, failed, sampled_at = result[source]
                for q in quotes:
                    tier = tier_for(q.get("title"), q.get("context"))
                    match = catalog.get(identity(dict(q, tier=tier))) if q.get("url") else None
                    if match and same_title(match["title"], q["title"]):
                        for field in ("listed_at", "product_updated_at"):
                            if match.get(field):
                                q[field] = match[field]
                        q["min_order_quantity"] = match["min_qty"]
                message = self._record(source, source, quotes, notes, failed=failed, observed=observed,
                                       quote_revision=quote_revision, sampled_at=sampled_at)
                report(f"{source} · {message}")
            now = self.clock().astimezone(BEIJING)
            cutoff = (now - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
            paused = {s["url"] for s in self.shops() if not s["enabled"]}
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                allow_16688 = self.platform_16688_enabled(db, quote_revision=quote_revision)
                excluded = product_filter.original_verification_keys(db)
                rows = [r for r in observed if r["scope"] not in paused and
                        (allow_16688 or not is_16688_offer(r)) and product_filter.key_for(r) not in excluded]
                decisions = {}
                market_metrics.finish_round(db, list(self._qualified(rows, now, decisions)), now,
                                            cadence_seconds=self.scan_interval_minutes(db) * 60)
                db.execute("DELETE FROM last_comparison")
                db.executemany("INSERT INTO last_comparison VALUES(?,?,?,?,?,?)",
                    [(offer_id, *result, now.strftime("%Y-%m-%d %H:%M:%S")) for offer_id,result in decisions.items()])
                self._finish_quote_round(db, quote_revision, now)
                db.execute("DELETE FROM samples WHERE checked_at<?", (cutoff,))
                db.execute("DELETE FROM offers WHERE checked_at<?", (cutoff,))
                email_pending = mail_delivery.has_pending(db)
            if email_pending:
                self._schedule_email()
            if self.notifier:
                market_metrics.deliver_pending(self.connect, self.notifier, self.clock)
            report("本轮结束，可查看各来源的采样状态")
        except BaseException:
            if quote_revision is not None:
                self._abort_quote_round(quote_revision)
            raise
        finally:
            if lockfile:
                lockfile.close()
            self._active_quote_revision = None
            self.latch.release()

    def _schedule_email(self):
        with self._mail_guard:
            if self._closed.is_set():
                return
            if self._mail_worker is not None:
                self._mail_again = True
                return
            self._mail_worker = threading.Thread(target=self._submit_email, daemon=True, name="SMTP price alerts")
            self._mail_worker.start()

    def _submit_email(self):
        while True:
            try:
                mail_delivery.deliver_pending(self.connect, self.clock, self._closed.is_set)
            except sqlite3.Error:
                # A later round can reclaim fresh pending rows. A failed write
                # after handoff leaves the claim to expire as an unknown result.
                pass
            with self._mail_guard:
                if not self._mail_again or self._closed.is_set():
                    self._mail_worker = None
                    return
                self._mail_again = False

    def trend(self, tier, metric):
        with self.connect() as db:
            return market_metrics.trend(db, tier, metric, self.clock())

    def alert_preferences(self):
        with self.connect() as db:
            return market_metrics.alert_preferences(db)

    def set_alert_preferences(self, threshold, inclusive=False, enabled=True):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return market_metrics.set_alert_preferences(db, threshold, inclusive, enabled)

    def alert_preferences_by_tier(self):
        with self.connect() as db:
            return market_metrics.alert_preferences_by_tier(db)

    def set_alert_preferences_by_tier(self, rules):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return market_metrics.set_alert_preferences_by_tier(db, rules)

    def alerts(self, tier=None):
        with self.connect() as db:
            return market_metrics.alerts(db, tier, self.clock())

    def blocked_offers(self):
        with self.connect() as db:
            return product_filter.blocked_rows(db)

    def set_offer_blocked(self, offer, blocked=True):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = product_filter.set_blocked(db, offer, blocked)
            if blocked:
                market_metrics.cancel_excluded_alerts(db)
            return result

    def email_preferences(self):
        with self.connect() as db:
            return mail_delivery.preferences(db)

    def set_email_preferences(self, recipient, sender, host, port, security, enabled, password=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return mail_delivery.configure(db, recipient, sender, host, port, security, enabled, password)

    def email_status(self):
        with self.connect() as db:
            return mail_delivery.status(db)

    def test_email(self):
        return mail_delivery.test(self.connect)

    def latest(self):
        with self.connect() as db:
            rows = [dict(r) for r in db.execute(f"""SELECT o.*,s.enabled,c.total AS trend_total,c.hourly AS trend_hourly,
                c.reason AS trend_reason,c.hourly_reason AS trend_hourly_reason,c.checked_at AS trend_checked_at
                FROM offers o LEFT JOIN shops s ON o.scope=s.url LEFT JOIN last_comparison c ON c.offer_id=o.id
                WHERE {product_filter.CURRENT_OFFER} AND {VISIBLE_PLATFORM}
                ORDER BY o.seen DESC, o.checked_at DESC, o.tier, o.shop, o.title""", (HOST_16688,))]
        return self._format_quotes(rows)

    @staticmethod
    def _init_quote_view_version(db):
        db.execute("""CREATE TABLE IF NOT EXISTS quote_view_version(
            id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO quote_view_version VALUES(1,0)")
        # Only writes affecting the quote projection invalidate its snapshot.
        # The counter advances in the writer's own transaction, including from
        # another process, and rolls back with the underlying change.
        for table in ("quote_round", "quote_round_offers", "offers", "shops", "last_comparison",
                      "blocked_products", "original_verification_services", "platform_options"):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                event = "UPDATE OF url,enabled" if table == "shops" and operation == "UPDATE" else operation
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS quote_view_{table}_{operation}
                    AFTER {event} ON {table} BEGIN
                    UPDATE quote_view_version SET revision=revision+1 WHERE id=1;
                    END""")

    @staticmethod
    def _read_latest_round(db):
        state = db.execute("""SELECT revision,started_at,completed_at FROM quote_round
            WHERE id=1 AND discarded=0""").fetchone()
        if state is None:
            return None, []
        complete = state["completed_at"] is not None
        rows = [dict(r) for r in db.execute(f"""SELECT o.*,s.enabled,c.total AS trend_total,c.hourly AS trend_hourly,
            c.reason AS trend_reason,c.hourly_reason AS trend_hourly_reason,c.checked_at AS trend_checked_at
            FROM quote_round_offers q JOIN offers o ON o.id=q.offer_id LEFT JOIN shops s ON o.scope=s.url
            LEFT JOIN last_comparison c ON c.offer_id=o.id AND ?
            WHERE {product_filter.CURRENT_OFFER} AND o.seen=1 AND o.source_stale=0 AND {VISIBLE_PLATFORM}
            ORDER BY o.checked_at DESC,o.tier,o.shop,o.title""", (complete, HOST_16688))]
        return dict(state), rows

    def latest_round(self):
        """Read one consistent quote-table revision, including live rows during a scan."""
        with self.connect() as db:
            db.execute("BEGIN")
            state, rows = self._read_latest_round(db)
        if rows:
            rows = self._format_quotes(rows, table=True, active=state["completed_at"] is None)
        return state, rows

    def _quote_shop_stamp(self):
        path = self.portable.path
        if path is None:
            return None
        try:
            stamp = path.stat()
        except OSError:
            return path, None
        return path, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size

    def latest_round_if_changed(self, token=None):
        """Return an opaque token and the quote projection when it needs refreshing."""
        shops = self._quote_shop_stamp()
        with self.connect() as db:
            db.execute("BEGIN")
            revision = db.execute("SELECT revision FROM quote_view_version WHERE id=1").fetchone()[0]
            now = self.clock().astimezone(BEIJING)
            identity = self.db, revision, shops
            if token is not None:
                previous, displayed_at, valid_until = token
                if previous == identity and displayed_at <= now and (valid_until is None or now < valid_until):
                    return token, None
            state, rows = self._read_latest_round(db)
        refresh_times = []
        if rows:
            rows = self._format_quotes(rows, table=True, active=state["completed_at"] is None,
                                       now=now, refresh_times=refresh_times)
        return (identity, now, min(refresh_times, default=None)), (state, rows)

    def _format_quotes(self, rows, *, table=False, active=False, now=None, refresh_times=None):
        now = now or self.clock().astimezone(BEIJING)
        cutoff = (now - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        configured = self.portable.get()
        visible = []
        for r in rows:
            if r["scope"] in configured:
                r["enabled"] = configured[r["scope"]]["enabled"]
            if table and r["enabled"] == 0:
                continue
            expiry, hours, deadline = pricing_window(r["title"], r["listed_at"] or None, now)
            r["total_price"], r["hourly_price"] = amounts(r["price"], r["min_qty"], hours)
            # The table polls twice a second. Whole minutes keep a stable row
            # between changes and rounding up preserves inclusive hour cutoffs.
            r["remaining_hours"] = ceil(hours * 60) / 60 if hours is not None else None
            if r["enabled"] == 0:
                status = "店铺已暂停"
            elif not r["seen"]:
                status = "本轮未核实"
            elif r["source_stale"] or r["checked_at"] < cutoff:
                status = "上次记录"
            else:
                status = ""
            if refresh_times is not None:
                if not status:
                    checked = datetime.fromisoformat(r["checked_at"]).replace(tzinfo=BEIJING)
                    refresh_times.append(checked + timedelta(minutes=15, seconds=1))
                if deadline is not None and deadline > now:
                    refresh_times.append(deadline)
            if active:
                r["trend_total"] = r["trend_hourly"] = None
                r["trend_reason"] = r["trend_hourly_reason"] = "本轮采样结束后更新比价结果"
            elif status or r["trend_total"] is None:
                r["trend_total"] = r["trend_hourly"] = False
                r["trend_reason"] = r["trend_hourly_reason"] = status or "最近完成的一轮尚无此报价的核实记录"
            else:
                r["trend_total"] = bool(r["trend_total"])
                r["trend_hourly"] = bool(r["trend_hourly"])
            r["stock"] = None if status or r["stock"] is None else bool(r["stock"])
            base = status or ("聚合报价" if r["source"] in AGGREGATORS else "店内标价")
            minimum = f"单价 {r['price']} · {r['min_qty']:g} 件起购" if r["min_qty"] and r["min_qty"] > 1 else ""
            r["status"] = " · ".join(filter(None, (base, expiry, minimum)))
            if expiry == "已到期":
                r["stock"] = None
            visible.append(r)
        if visible and refresh_times is not None:
            # Estimates and partial dates can change without an exact deadline.
            refresh_times.append(now.replace(second=0, microsecond=0) + timedelta(minutes=1))
        return visible

    def history(self, row):
        with self.connect() as db:
            records = [dict(r) for r in db.execute(f"""SELECT s.checked_at,s.price,s.currency,s.stock,
                s.total_price,s.hourly_price,s.product_updated_at,s.observed_change_at
                FROM samples s JOIN offers o ON o.id=s.offer_id
                WHERE s.offer_id=? AND {product_filter.VISIBLE_OFFER} ORDER BY s.checked_at DESC""", (row["id"],))]
        for r in records:
            r["stock"] = None if r["stock"] is None else bool(r["stock"])
        return records

    def saved_history(self, *, hours=14 * 24, tier=None, source=None, stock="all",
                      search="", before=None, limit=201):
        """Read a page of saved samples, including products absent from the current round."""
        now = self.clock().astimezone(BEIJING)
        cutoff = now - timedelta(hours=min(hours, market_metrics.HISTORY_SECONDS / 3600))
        clauses = ["s.checked_at>=?", product_filter.VISIBLE_OFFER]
        parameters = [cutoff.strftime("%Y-%m-%d %H:%M:%S")]
        if before is not None:
            clauses.append("(s.checked_at,s.offer_id)<(?,?)")
            parameters.extend(before)
        if tier is not None:
            clauses.append("o.tier=?")
            parameters.append(tier)
        if source:
            clauses.append("o.source=?")
            parameters.append(source)
        stock_clause = {"all": "", "in": "s.stock=1", "out": "s.stock=0", "unknown": "s.stock IS NULL"}[stock]
        if stock_clause:
            clauses.append(stock_clause)
        term = search.strip().lower()
        if term:
            clauses.append("(instr(lower(o.title),?) OR instr(lower(o.shop),?) OR instr(lower(o.url),?))")
            parameters.extend((term, term, term))

        # For a product filter, match each title or shop once and use the index
        # on its samples. An unfiltered page walks the sample time index instead.
        tables = "offers o CROSS JOIN samples s" if tier is not None or source or term else "samples s JOIN offers o"
        where = " AND ".join(clauses)
        query = f"""SELECT s.offer_id,o.url,o.tier,o.variant,o.title,o.shop,o.source,
                    s.checked_at,s.price,s.currency,s.stock,s.total_price,s.hourly_price,
                    s.product_updated_at,s.observed_change_at
                    FROM {tables} ON o.id=s.offer_id WHERE {where}
                    ORDER BY s.checked_at DESC,s.offer_id DESC LIMIT ?"""
        parameters.append(max(1, min(limit, 501)))
        with self.connect() as db:
            records = [dict(row) for row in db.execute(query, parameters)]
        for row in records:
            row["stock"] = None if row["stock"] is None else bool(row["stock"])
        return records
