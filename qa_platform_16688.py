"""Exercise the 16688 switch with offline catalogue and PriceAI responses."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from monitor_core import BEIJING, Monitor, PRICEAI, STORE
from qa_core import BASE as STORE_16688, DATA, catalog_item


START = datetime(2026, 12, 5, 20, tzinfo=BEIJING)
CHAIN = "https://wzyp.cn"
CHAIN_SHOP = CHAIN + "/shop/qa-chain"
CHAIN_ITEM = CHAIN + "/item/item-chain"
CHAIN_CATALOGUE = CHAIN + "/shopApi/Shop/goodsList"
SIX_SHOP = STORE_16688 + "/shop/S1901"
SIX_ITEM = STORE_16688 + "/goods/G1901"
SIX_CATALOGUE = STORE_16688 + "/shopApi/goods/list"
SIX_ALIASES = ("16688.com.cn", "www.16688.com.cn", "16688.store", "www.16688.store")
TITLE_SIX = "5x Team 头车｜上车后可用5小时"
TITLE_CHAIN = "5x Team 三车｜上车后可用4小时"


class Market:
    def __init__(self):
        self.now = START
        self.six_price = 13
        self.requests = []
        self.six_wait = None
        self.snapshot_wait = None
        self.chain_started = Event()
        self.entries = [self.offer(SIX_ITEM, TITLE_SIX, SIX_SHOP, source_id="16688-s1901"),
                        self.offer(CHAIN_ITEM, TITLE_CHAIN, CHAIN_SHOP, price=11)]
        self.extra_entries = []

    def offer(self, url, title, shop_url="", *, price=8, source_id=""):
        name = "测试链动" if url == CHAIN_ITEM else "测试 16688"
        fields = {"title": title, "price": price, "currency": "CNY", "url": url,
                  "source_store_name": name, "effective_status": "available"}
        if shop_url:
            fields["source_store_url"] = shop_url
        if source_id:
            fields["source_id"] = source_id
        return fields

    def fetch(self, url, payload=None):
        self.requests.append(url)
        snapshot_id = f"switch-fixture-{int(self.now.timestamp())}"
        snapshot_url = DATA + "/v1/snapshots/" + snapshot_id + ".json"
        stamp = self.now.isoformat()
        if url == DATA + "/latest.json":
            result = {"schema_version": "price-radar.v1", "snapshot_id": snapshot_id,
                      "snapshot_url": snapshot_url, "generated_at": stamp}
        elif url == snapshot_url:
            if self.snapshot_wait is not None:
                entered, resume = self.snapshot_wait
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError("The test did not release the PriceAI snapshot")
            result = {"schema_version": "price-radar.v1", "snapshot_id": snapshot_id, "products": [{
                "slug": "chatgpt-team-business", "snapshot_generated_at": stamp,
                "top_offers": [dict(row, verified_at=stamp) for row in self.entries],
                "presets": [{"id": "team_car_rotation", "generated_at": stamp,
                             "top_offers": [dict(row, verified_at=stamp) for row in self.extra_entries]}],
            }]}
        elif url == SIX_CATALOGUE and payload["shop_no"] == "S1901":
            if self.six_wait is not None:
                entered, resume = self.six_wait
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError("The test did not release the 16688 catalogue response")
            item = catalog_item("S1901", "G1901", TITLE_SIX, price=self.six_price)
            item["create_time"] = self.now.timestamp()
            result = {"code": 1, "data": {"list": [item]}}
        elif url == CHAIN_CATALOGUE and payload["token"] == "qa-chain":
            self.chain_started.set()
            result = {"code": 1, "data": {"total": 1, "list": [
                {"goods_key": "item-chain", "name": TITLE_CHAIN, "price": 12, "extend": {"stock_count": 3}}
            ]}}
        else:
            raise AssertionError(f"Unexpected fixture request {url}")
        return url, "application/json", json.dumps(result, ensure_ascii=False).encode()


@unittest.skipUnless(sys.platform == "win32", "Windows desktop lock")
class Platform16688Tests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.market = Market()
        self.notify = Mock(return_value=(True, "已提交 Windows"))
        self.starter = (("测试 16688", SIX_SHOP), ("测试链动", CHAIN_SHOP))
        self.monitor = self.open_monitor()

    def open_monitor(self):
        monitor = Monitor(self.folder, fetch=self.market.fetch, starter_shops=self.starter,
                          notifier=self.notify, clock=lambda: self.market.now)
        self.addCleanup(monitor.close)
        return monitor

    def sample(self, minutes):
        self.market.now = START + timedelta(minutes=minutes)
        self.market.requests.clear()
        self.market.chain_started.clear()
        with patch("price_source.datetime", wraps=datetime) as clock, patch(
                "monitor_core.fetch_pricememo", return_value=([], [], [])):
            clock.now.return_value = self.market.now
            self.monitor.refresh()

    def current(self):
        state, rows = self.monitor.latest_round()
        self.assertIsNotNone(state["completed_at"])
        return {(row["url"], row["source"]) for row in rows}

    def assert_only_chain(self):
        self.assertEqual(self.current(), {(CHAIN_ITEM, STORE), (CHAIN_ITEM, PRICEAI)})

    def shop_inventory(self):
        return [(row["url"], row["name"], row["enabled"], row["origin"]) for row in self.monitor.shops()]

    def test_fresh_default_skips_all_aliases_and_mirrors_attributed_by_priceai(self):
        for index, host in enumerate(SIX_ALIASES, 1910):
            self.monitor.set_shop(f"测试 16688 {index}", f"https://{host}/shop/S{index}")
        configured = self.monitor.shops()
        self.market.entries = [self.market.offer(f"https://{host}/goods/G{index}", TITLE_SIX)
                               for index, host in enumerate(SIX_ALIASES, 1910)] + [self.market.entries[-1]]
        self.market.extra_entries = [
            self.market.offer("https://redirect.example.invalid/by-shop", TITLE_SIX, SIX_SHOP),
            self.market.offer("https://redirect.example.invalid/by-source-id", TITLE_SIX, source_id="16688-s1901"),
        ]
        self.assertFalse(self.monitor.platform_16688_enabled())
        self.sample(0)
        self.assertEqual(self.monitor.shops(), configured)
        self.assertEqual(sum(row["platform_paused"] for row in configured), len(SIX_ALIASES) + 1)
        self.assertEqual(self.market.requests.count(CHAIN_CATALOGUE), 1)
        self.assertTrue(all(url.startswith((CHAIN, DATA)) for url in self.market.requests), self.market.requests)
        self.assert_only_chain()
        self.assertEqual(self.monitor.trend(1, "total"), [])
        self.assertEqual([(row["url"], row["value"]) for row in self.monitor.trend(3, "hourly")],
                         [(CHAIN_ITEM, "3.00")])
        self.assertEqual([call.args[0]["url"] for call in self.notify.call_args_list], [CHAIN_ITEM])

    def test_off_preserves_history_and_shops_and_reenabled_waits_for_next_scan(self):
        self.monitor.set_platform_16688_enabled(True)
        self.monitor = self.open_monitor()
        self.assertTrue(self.monitor.platform_16688_enabled())
        self.sample(0)
        self.assertIn((SIX_ITEM, STORE), self.current())
        self.assertIn((SIX_ITEM, PRICEAI), self.current())
        self.assertIn(CHAIN_CATALOGUE, self.market.requests)
        self.assertIn(SIX_CATALOGUE, self.market.requests)
        self.assertCountEqual([call.args[0]["url"] for call in self.notify.call_args_list],
                              [SIX_ITEM, CHAIN_ITEM])
        store_record = next(row for row in self.monitor.latest_round()[1]
                            if row["url"] == SIX_ITEM and row["source"] == STORE)
        previous_history = self.monitor.saved_history(search="G1901")
        self.assertEqual(len(previous_history), 2)
        configured = self.shop_inventory()
        token, _ = self.monitor.latest_round_if_changed()

        another = self.open_monitor()
        another.set_platform_16688_enabled(False)
        self.assertFalse(self.monitor.platform_16688_enabled())
        fresh_token, changed = self.monitor.latest_round_if_changed(token)
        self.assertNotEqual(fresh_token, token)
        self.assertTrue(changed)
        self.assert_only_chain()
        self.assertEqual(self.shop_inventory(), configured)
        self.assertEqual({row["url"] for row in self.monitor.shops() if row["platform_paused"]}, {SIX_SHOP})
        self.assertEqual(self.monitor.saved_history(search="G1901"), previous_history)
        self.assertEqual(self.monitor.history(store_record)[0]["price"], "13.00")
        self.assertEqual([row["value"] for row in self.monitor.trend(1, "total")], ["13.00"])

        self.monitor = self.open_monitor()
        self.assertFalse(self.monitor.platform_16688_enabled())
        self.sample(5)
        self.assert_only_chain()
        self.assertNotIn(SIX_CATALOGUE, self.market.requests)
        self.assertEqual(self.monitor.saved_history(search="G1901"), previous_history)

        self.monitor.set_platform_16688_enabled(True)
        self.monitor = self.open_monitor()
        self.assertTrue(self.monitor.platform_16688_enabled())
        self.assert_only_chain()
        self.notify.reset_mock()
        self.market.six_price = 9
        self.sample(10)
        self.assertIn((SIX_ITEM, STORE), self.current())
        self.assertIn((SIX_ITEM, PRICEAI), self.current())
        self.assertEqual([row["value"] for row in self.monitor.trend(1, "total")], ["13.00", "9.00"])
        self.assertEqual([row["value"] for row in self.monitor.trend(1, "hourly")], ["2.60", "1.80"])
        self.assertEqual([call.args[0]["url"] for call in self.notify.call_args_list], [SIX_ITEM])

    def test_close_during_inflight_catalogue_ignores_its_response_and_other_store_continues(self):
        self.monitor.set_platform_16688_enabled(True)
        entered, resume = Event(), Event()
        self.market.six_wait = entered, resume
        setter = self.open_monitor()
        with ThreadPoolExecutor(max_workers=1) as workers:
            sampling = workers.submit(self.sample, 0)
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.market.chain_started.wait(4), "The other platform did not run concurrently")
                setter.set_platform_16688_enabled(False)
            finally:
                resume.set()
            sampling.result(timeout=5)

        self.assert_only_chain()
        self.assertEqual(self.monitor.saved_history(search="G1901"), [])
        self.assertEqual(self.monitor.trend(1, "total"), [])
        self.assertEqual([call.args[0]["url"] for call in self.notify.call_args_list], [CHAIN_ITEM])
        self.monitor.set_platform_16688_enabled(True)
        self.assert_only_chain()
        self.market.six_wait = None
        self.sample(5)
        self.assertIn((SIX_ITEM, STORE), self.current())
        self.assertEqual([row["value"] for row in self.monitor.trend(1, "total")], ["13.00"])

    def test_reopen_during_inflight_catalogue_does_not_admit_the_old_generation(self):
        self.monitor.set_platform_16688_enabled(True)
        entered, resume = Event(), Event()
        self.market.six_wait = entered, resume
        setter = self.open_monitor()
        with ThreadPoolExecutor(max_workers=1) as workers:
            sampling = workers.submit(self.sample, 0)
            try:
                self.assertTrue(entered.wait(4))
                setter.set_platform_16688_enabled(False)
                setter.set_platform_16688_enabled(True)
            finally:
                resume.set()
            sampling.result(timeout=5)
        self.assert_only_chain()
        self.assertEqual(self.monitor.saved_history(search="G1901"), [])
        self.assertEqual(self.monitor.trend(1, "total"), [])
        self.market.six_wait = None
        self.sample(5)
        self.assertIn((SIX_ITEM, STORE), self.current())
        self.assertEqual([point["value"] for point in self.monitor.trend(1, "total")], ["13.00"])

    def test_enabling_during_disabled_round_defers_late_priceai_store_until_next_round(self):
        self.starter = (("测试链动", CHAIN_SHOP),)
        self.folder = self.folder / "undiscovered"
        self.monitor = self.open_monitor()
        self.assertEqual([row["url"] for row in self.monitor.shops()], [CHAIN_SHOP])
        self.assertFalse(self.monitor.platform_16688_enabled())
        entered, resume = Event(), Event()
        self.market.snapshot_wait = entered, resume
        with ThreadPoolExecutor(max_workers=1) as workers:
            sampling = workers.submit(self.sample, 0)
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(self.market.chain_started.wait(4))
                self.monitor.set_platform_16688_enabled(True)
            finally:
                resume.set()
            sampling.result(timeout=5)
        self.assert_only_chain()
        self.assertNotIn(SIX_CATALOGUE, self.market.requests)
        self.assertIn(SIX_SHOP, {row["url"] for row in self.monitor.shops()})
        self.assertEqual(self.monitor.saved_history(search="G1901"), [])
        self.market.snapshot_wait = None
        self.sample(5)
        self.assertIn(SIX_CATALOGUE, self.market.requests)
        self.assertIn((SIX_ITEM, STORE), self.current())

    def test_old_profile_with_completed_16688_quotes_starts_disabled_and_keeps_samples(self):
        # Only supply legacy tables used by the fixture. Monitor creates the other tables on open.
        folder = self.folder / "pre-toggle"
        folder.mkdir()
        stamp = START.strftime("%Y-%m-%d %H:%M:%S")
        alias = "https://16688.store/goods/g1901?utm_source=priceai"
        epoch = START.timestamp()
        with closing(sqlite3.connect(folder / "monitor.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE shops(url TEXT PRIMARY KEY,name TEXT,enabled INTEGER,origin TEXT,seed TEXT,last_visit INTEGER);
                CREATE TABLE offers(id INTEGER PRIMARY KEY,scope TEXT,url TEXT,variant TEXT,tier INTEGER,
                    title TEXT,price TEXT,currency TEXT,stock INTEGER,shop TEXT,source TEXT,
                    checked_at TEXT,source_time TEXT,listed_at TEXT,source_stale INTEGER,seen INTEGER,change TEXT,
                    min_qty REAL,product_updated_at TEXT,observed_change_at TEXT,normalized_product TEXT,
                    UNIQUE(scope,url,variant,tier));
                CREATE TABLE samples(offer_id INTEGER,checked_at TEXT,price TEXT,currency TEXT,stock INTEGER,
                    total_price TEXT,hourly_price TEXT,product_updated_at TEXT,observed_change_at TEXT,
                    UNIQUE(offer_id,checked_at));
                CREATE TABLE quote_round(id INTEGER PRIMARY KEY,revision INTEGER,started_at REAL,
                    completed_at REAL,discarded INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE quote_round_offers(offer_id INTEGER PRIMARY KEY);
                PRAGMA user_version=2;
            """)
            db.execute("INSERT INTO shops VALUES(?,?,1,'手动添加',?,0)",
                       (SIX_SHOP, "旧店铺", json.dumps({"url": SIX_SHOP, "name": "旧店铺"})))
            db.execute("INSERT INTO quote_round VALUES(1,1,?,?,0)", (epoch, epoch))
            for offer_id, source, scope, url in ((1, STORE, SIX_SHOP, SIX_ITEM), (2, PRICEAI, PRICEAI, alias)):
                db.execute("""INSERT INTO offers(id,scope,url,variant,tier,title,price,currency,stock,shop,source,
                    checked_at,source_time,listed_at,source_stale,seen,change,min_qty,normalized_product)
                    VALUES(?,?,?,'',1,?,'13.00','CNY',1,'旧店铺',?,?,'','',0,1,'',1,?)""",
                           (offer_id, scope, url, TITLE_SIX, source, stamp, SIX_ITEM))
                db.execute("INSERT INTO samples VALUES(?,?,'13.00','CNY',1,'13.00','2.60',NULL,NULL)",
                           (offer_id, stamp))
                db.execute("INSERT INTO quote_round_offers VALUES(?)", (offer_id,))

        self.folder = folder
        self.starter = ()
        self.monitor = self.open_monitor()
        self.assertFalse(self.monitor.platform_16688_enabled())
        self.assertEqual(self.current(), set())
        self.assertEqual({(row["url"], row["source"]) for row in self.monitor.saved_history()},
                         {(SIX_ITEM, STORE), (alias, PRICEAI)})
        self.assertEqual([(row["name"], bool(row["enabled"])) for row in self.monitor.shops()], [("旧店铺", True)])
        self.monitor.set_platform_16688_enabled(True)
        self.assertEqual(self.current(), set())


if __name__ == "__main__":
    unittest.main()
