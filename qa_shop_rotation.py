"""Check catalogue fairness and market coverage through complete monitor rounds."""

import json
import unittest
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from monitor_core import BEIJING, Monitor


CHAIN = "https://wzyp.cn"
PORTABLE_SHOP = CHAIN + "/shop/A"
SECOND_SHOP = CHAIN + "/shop/B"
THIRD_SHOP = CHAIN + "/shop/C"
PAUSED_SHOP = CHAIN + "/shop/D"
OTHER_SHOP = "https://www.16688.com.cn/shop/S101"
START = datetime(2026, 12, 3, 18, tzinfo=BEIJING)


class CatalogueRotationTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        self.folder = Path(scratch) / "data"
        self.configuration = Path(scratch) / "常用店铺.json"
        self.configuration.write_text(json.dumps({"shops": [{"url": PORTABLE_SHOP}]}), encoding="utf-8")
        self.now = START
        self.calls = []
        self.delivered = []
        self.chain_capacity = 1
        self.next_pages = {}
        fake_time = SimpleNamespace(time=lambda: self.now.timestamp(),
                                    time_ns=lambda: int(self.now.timestamp()) * 1_000_000_000)
        self.enterContext(patch("monitor_core.time", fake_time))
        self.enterContext(patch("monitor_core.fetch_priceai", return_value=([], [], [])))
        self.enterContext(patch("monitor_core.fetch_pricememo", return_value=([], [], [])))
        self.enterContext(patch("monitor_core.discover_shop", side_effect=self.catalogue))
        self.monitor = self.reopen()
        self.monitor.set_platform_16688_enabled(True)
        self.monitor.set_shop("暂停中", PAUSED_SHOP, enabled=False)

    def reopen(self):
        return Monitor(self.folder, starter_shops=(("B", SECOND_SHOP), ("C", THIRD_SHOP), ("另一平台", OTHER_SHOP)),
                       notifier=self.notify, clock=lambda: self.now, shop_list=self.configuration)

    def notify(self, event):
        self.delivered.append(event)
        return True, "已提交"

    def catalogue(self, seed, fetch):
        url = seed["url"]
        self.calls.append(url)
        if url.startswith(CHAIN):
            if self.chain_capacity == 0:
                self.monitor.delay_host("wzyp.cn", self.now.timestamp() + 90)
                raise RuntimeError("模拟店铺目录限流")
            self.chain_capacity -= 1
            product = CHAIN + "/item/" + url.rsplit("/", 1)[1].lower()
            title, price = "10x Team 二车 上车后5小时踢", 12
        else:
            product = "https://www.16688.com.cn/goods/G1001"
            title, price = "10x Team 三车 上车后5小时踢", 28
        if url in self.next_pages:
            seed.update(next_page=self.next_pages[url], next_page_size=40)
        return [dict(title=title, price=price, stock=True, shop=seed["name"], shop_url=url, url=product)], []

    def advance(self, seconds=300):
        self.now += timedelta(seconds=seconds)
        self.calls.clear()
        self.chain_capacity = 1
        self.monitor = self.reopen()

    def test_paused_requests_wait_without_losing_real_quotes_or_rotation(self):
        self.monitor.refresh()
        self.assertEqual([url for url in self.calls if url.startswith(CHAIN)], [PORTABLE_SHOP, SECOND_SHOP])
        self.assertIn(OTHER_SHOP, self.calls)
        self.assertEqual(self.monitor.trend(2, "total")[-1]["shop"], "A")
        self.assertEqual(self.monitor.trend(2, "hourly")[-1]["value"], "2.40")
        self.assertEqual(self.monitor.trend(3, "total")[-1]["shop"], "另一平台")
        self.assertEqual([alert["shop"] for alert in self.delivered], ["A"])
        visits = self.monitor._all_shops()
        self.assertGreater(visits[SECOND_SHOP]["last_visit"], visits[PORTABLE_SHOP]["last_visit"])
        self.assertEqual(visits[THIRD_SHOP]["last_visit"], 0)
        self.assertTrue(any("1 家店铺等待复查" in status["message"] for status in self.monitor.statuses()))

        self.advance(30)
        self.monitor.refresh()
        self.assertEqual(self.calls, [OTHER_SHOP])
        self.assertEqual(self.monitor._all_shops()[THIRD_SHOP]["last_visit"], 0)
        self.assertEqual([alert["shop"] for alert in self.delivered], ["A"])
        old = next(quote for quote in self.monitor.latest() if quote["shop"] == "A")
        self.assertIsNone(old["stock"])
        self.assertIn("本轮未核实", old["status"])

        self.advance()
        self.monitor.refresh()
        self.assertEqual([url for url in self.calls if url.startswith(CHAIN)], [THIRD_SHOP, PORTABLE_SHOP])
        self.assertEqual(self.monitor.trend(2, "total")[-1]["shop"], "C")
        self.assertEqual([alert["shop"] for alert in self.delivered], ["A", "C"])
        self.advance()
        self.monitor.refresh()
        self.assertEqual([url for url in self.calls if url.startswith(CHAIN)], [SECOND_SHOP, THIRD_SHOP])
        self.assertEqual(self.monitor.trend(2, "total")[-1]["shop"], "B")
        self.assertEqual([alert["shop"] for alert in self.delivered], ["A", "C", "B"])

    def test_busy_catalogue_host_overlaps_other_platform_and_every_shop_runs(self):
        self.chain_capacity = 3
        chain_waiting, other_finished, saw_overlap = Event(), Event(), Event()

        def concurrent_catalogue(seed, fetch):
            if seed["url"] == PORTABLE_SHOP:
                chain_waiting.set()
                if other_finished.wait(3):
                    saw_overlap.set()
            if seed["url"] == OTHER_SHOP and chain_waiting.wait(3):
                other_finished.set()
            return self.catalogue(seed, fetch)

        with patch("monitor_core.discover_shop", side_effect=concurrent_catalogue):
            self.monitor.refresh()
        self.assertTrue(saw_overlap.is_set())
        self.assertCountEqual(self.calls, [PORTABLE_SHOP, SECOND_SHOP, THIRD_SHOP, OTHER_SHOP])
        self.assertEqual(self.monitor.trend(3, "total")[-1]["shop"], "另一平台")
        self.assertGreater(self.monitor._all_shops()[SECOND_SHOP]["last_visit"], 0)

    def test_priceai_overlaps_existing_stores_and_appends_a_discovered_store(self):
        self.chain_capacity = 4
        added = CHAIN + "/shop/E"
        store_started, snapshot_started = Event(), Event()

        def snapshot(*args, **kwargs):
            snapshot_started.set()
            if not store_started.wait(3):
                raise TimeoutError("store worker did not run alongside PriceAI")
            return [], [{"url": added, "name": "E"}], []

        def catalogue(seed, fetch):
            if seed["url"] == PORTABLE_SHOP:
                store_started.set()
                if not snapshot_started.wait(3):
                    raise TimeoutError("PriceAI did not run alongside store worker")
            return self.catalogue(seed, fetch)

        with patch("monitor_core.fetch_priceai", side_effect=snapshot), patch("monitor_core.discover_shop", side_effect=catalogue):
            self.monitor.refresh()
        self.assertIn(added, self.calls)
        self.assertEqual(self.monitor.latest_round()[0]["completed_at"], self.now.timestamp())

    def test_details_of_completed_platform_overlap_other_catalogues_without_duplicate_requests(self):
        self.chain_capacity = 3
        chain_started, detail_finished, overlapped = Event(), Event(), Event()
        checked = []
        title = "10x Team 三车 上车后5小时踢"
        ranked = dict(title=title, price=9, stock=True, shop="另一平台",
                      url="https://www.16688.com.cn/goods/G1002")
        alternatives = [
            ranked,
            dict(ranked, url="https://16688.store/goods/g1002?utm_source=priceai"),
            dict(ranked, url="https://16688.store/goods/g1001?utm_source=priceai"),
        ]

        def catalogue(seed, fetch):
            if seed["url"] == PORTABLE_SHOP:
                chain_started.set()
                if detail_finished.wait(3):
                    overlapped.set()
            return self.catalogue(seed, fetch)

        def detail(quote, _fetch):
            checked.append(quote["url"])
            if chain_started.is_set():
                detail_finished.set()
            return dict(quote, price=8, shop_url=OTHER_SHOP), ""

        with (patch("monitor_core.fetch_priceai", return_value=(alternatives, [], [])),
              patch("monitor_core.discover_shop", side_effect=catalogue),
              patch("monitor_core.confirm_product", side_effect=detail)):
            self.monitor.refresh()
        self.assertTrue(overlapped.is_set())
        self.assertEqual(checked, [ranked["url"]])
        self.assertCountEqual(self.calls, [PORTABLE_SHOP, SECOND_SHOP, THIRD_SHOP, OTHER_SHOP])
        self.assertEqual(self.monitor.trend(3, "total")[-1]["value"], "8.00")

    def test_priceai_seed_attribution_applies_to_generic_quote_and_catalogue(self):
        shop = "https://example.org/shop/shared"
        item = "https://example.org/item/ranked"
        quote = dict(title="10x Team 头车 上车后5小时踢", price=12, stock=True, shop="来源店", url=item)
        seed = dict(url=shop, product_url=item, name="来源店", source_id="16688-s1901")

        def catalogue(_seed, _fetch):
            return [], []

        def detail(candidate, _fetch):
            return candidate, ""

        with (patch("monitor_core.fetch_priceai", return_value=([quote], [seed], [])),
              patch("monitor_core.discover_shop", side_effect=catalogue) as scan,
              patch("monitor_core.confirm_product", side_effect=detail) as confirm):
            self.monitor.set_platform_16688_enabled(False)
            self.monitor.refresh()
            confirm.assert_not_called()
            self.assertNotIn(shop, [call.args[0]["url"] for call in scan.call_args_list])
            [discovered] = [row for row in self.monitor.shops() if row["url"] == shop]
            self.assertTrue(discovered["enabled"])
            self.assertTrue(discovered["platform_paused"])
            self.assertEqual(self.monitor.latest_round()[1], [])

            self.monitor.set_platform_16688_enabled(True)
            self.now += timedelta(minutes=5)
            self.monitor.refresh()
            confirm.assert_called_once()
            self.assertIn(shop, [call.args[0]["url"] for call in scan.call_args_list])
            quotes = self.monitor.latest_round()[1]
            self.assertCountEqual([row["source"] for row in quotes], ["PriceAI", "店铺"])
            self.assertTrue(all(row["is_16688"] for row in quotes))

            self.monitor.set_platform_16688_enabled(False)
            self.assertEqual(self.monitor.latest_round()[1], [])
            self.assertEqual(len(self.monitor.saved_history()), 2)

    def test_productive_shops_cover_each_category_before_normal_rotation(self):
        empty, extra = CHAIN + "/shop/E", CHAIN + "/shop/F"
        for url in (empty, extra):
            self.monitor.set_shop(url.rsplit("/", 1)[-1], url)

        def catalogue(seed, _fetch):
            url = seed["url"]
            titles = {
                PORTABLE_SHOP: ("ChatGPT Plus 成品",) * 3,
                THIRD_SHOP: ("10x Team 三车",),
                SECOND_SHOP: ("10x Team 头车", "10x Team 二车"),
                extra: ("ChatGPT Plus 成品",),
            }
            key = url.rsplit("/", 1)[-1].lower()
            rows = [dict(title=title, price=10, stock=True, shop=seed["name"], shop_url=url,
                         url=f"{CHAIN}/item/{key}{index}")
                    for index, title in enumerate(titles.get(url, ()))]
            return rows, []

        with patch("monitor_core.discover_shop", side_effect=catalogue):
            self.monitor.refresh()
        ordered = [empty, extra, THIRD_SHOP, SECOND_SHOP, PORTABLE_SHOP]
        shops = self.monitor._all_shops()
        queue = deque(shops[url] for url in ordered)
        self.monitor._prioritise_productive_shops({"wzyp.cn": queue})
        self.assertEqual([shop["url"] for shop in queue], [SECOND_SHOP, PORTABLE_SHOP, THIRD_SHOP, empty, extra])

        self.monitor.delay_host("wzyp.cn", self.now.timestamp() + 90)
        queue = deque(shops[url] for url in ordered)
        self.monitor._prioritise_productive_shops({"wzyp.cn": queue})
        self.assertEqual([shop["url"] for shop in queue], ordered)

    def test_window_close_stops_dispatching_and_discards_incomplete_quote_round(self):
        first_started, finish_request = Event(), Event()

        def catalogue(seed, fetch):
            if seed["url"] == PORTABLE_SHOP:
                first_started.set()
                finish_request.wait(3)
            return self.catalogue(seed, fetch)

        with patch("monitor_core.discover_shop", side_effect=catalogue):
            worker = Thread(target=self.monitor.refresh, daemon=True)
            worker.start()
            try:
                self.assertTrue(first_started.wait(3))
                self.monitor.close()
            finally:
                finish_request.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertNotIn(SECOND_SHOP, self.calls)
        self.assertNotIn(THIRD_SHOP, self.calls)
        self.assertEqual(self.monitor.latest_round(), (None, []))

    def test_linked_platform_hosts_share_pause_including_older_settings(self):
        alias = "https://pay.ldxp.cn/shop/E"
        self.monitor.set_shop("E", alias)
        with self.monitor.connect() as db:
            db.execute("INSERT INTO cooldown VALUES (?,?)", ("www.wzyp.cn", self.now.timestamp() + 300))
        self.monitor.delay_host("pay.ldxp.cn", self.now.timestamp() + 90)
        self.assertEqual(self.monitor.cooldown("ldxp.cn"), self.now.timestamp() + 300)
        self.monitor.refresh()
        self.assertEqual(self.calls, [OTHER_SHOP])
        self.assertEqual(self.monitor._all_shops()[alias]["last_visit"], 0)

    def test_only_legacy_second_pages_on_chain_reset_to_the_first_page(self):
        with self.monitor.connect() as db:
            db.execute("DROP TABLE portable_shop_progress")
            for shop, page in ((SECOND_SHOP, 2), (THIRD_SHOP, 5), (OTHER_SHOP, 2)):
                db.execute("UPDATE shops SET seed=? WHERE url=?", (json.dumps({"url": shop, "next_page": page}), shop))
        self.monitor = self.reopen()
        shops = self.monitor._all_shops()
        self.assertEqual([shops[url]["seed"]["next_page"] for url in (SECOND_SHOP, THIRD_SHOP, OTHER_SHOP)], [1, 5, 2])

        with self.monitor.connect() as db:
            db.execute("UPDATE shops SET seed=? WHERE url=?", (json.dumps({"url": SECOND_SHOP, "next_page": 2}), SECOND_SHOP))
        self.assertEqual(self.reopen()._all_shops()[SECOND_SHOP]["seed"]["next_page"], 2)

    def test_upgrade_prioritises_old_cooldown_skips_without_resetting_live_history(self):
        stocked = CHAIN + "/shop/E"
        self.monitor.set_shop("E", stocked)
        self.monitor._record(stocked, "E", [{"title": "10x Team 三车", "price": 14,
                                             "url": CHAIN + "/item/e", "stock": True}], [])
        waiting = "读取失败 · wzyp.cn 暂停请求至 12-03 18:27"
        platform_limit = "读取失败 · wzyp.cn 店铺目录暂时限流，暂停请求至 12-03 18:27"
        with self.monitor.connect() as db:
            db.execute("DROP TABLE portable_shop_progress")
            for url, message in ((SECOND_SHOP, waiting), (THIRD_SHOP, platform_limit),
                                 (PAUSED_SHOP, waiting), (stocked, waiting)):
                db.execute("UPDATE shops SET last_visit=100 WHERE url=?", (url,))
                db.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?)", (url, url, message, START.isoformat()))
        shops = self.reopen()._all_shops()
        self.assertEqual([shops[url]["last_visit"] for url in (SECOND_SHOP, THIRD_SHOP, PAUSED_SHOP, stocked)],
                         [0, 100, 100, 100])
        self.assertFalse(shops[PAUSED_SHOP]["enabled"])

    def test_portable_catalogue_cursor_survives_restarts_and_cooldown(self):
        self.next_pages[PORTABLE_SHOP] = 2
        self.monitor.refresh()
        self.advance(30)
        self.monitor.refresh()
        seed = self.monitor._all_shops()[PORTABLE_SHOP]["seed"]
        self.assertEqual((seed["next_page"], seed["next_page_size"]), (2, 40))
        self.monitor.toggle_shop(PORTABLE_SHOP, False)
        self.monitor.toggle_shop(PORTABLE_SHOP, True)
        self.assertNotIn("next_page", self.reopen()._all_shops()[PORTABLE_SHOP]["seed"])


if __name__ == "__main__":
    unittest.main()
