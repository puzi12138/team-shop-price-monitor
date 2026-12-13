"""Offline coverage for advancing one LDXP catalogue page per visit."""

import gzip
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from shop_catalog import ChainPageSizeRejected, LDXP_PAGE_SIZE, PAGE_SIZE, discover_shop


class Catalogue:
    def __init__(self, count=5):
        self.count = count
        self.page_cap = 2
        self.include_total = True
        self.fail_page = None
        self.reject_wide = None
        self.calls = []

    def fetch(self, url, data):
        assert url.endswith("/shopApi/Shop/goodsList"), url
        assert data["token"] == "test-store", data
        page, requested = data["current"], data["pageSize"]
        self.calls.append((page, requested))
        if page == self.fail_page:
            raise RuntimeError("店铺目录暂时限流")
        if self.reject_wide and requested > PAGE_SIZE:
            return url, "application/json", json.dumps({"code": 0, "msg": self.reject_wide}).encode()
        effective_width = min(self.page_cap, requested)
        start = (page - 1) * effective_width
        end = min(self.count, start + effective_width)
        products = [{"goods_key": f"item-{index}", "name": f"10X Team 二车 {index}",
                     "price": 12, "extend": {"stock_count": 5}} for index in range(start, end)]
        result = {"list": products}
        if self.include_total:
            result["total"] = self.count
        return url, "application/json", json.dumps({"code": 1, "data": result}).encode()


class ChainCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = Catalogue()
        self.seed = {"name": "测试店铺", "url": "https://wzyp.cn/shop/test-store"}

    def visit(self):
        rows, _ = discover_shop(self.seed, self.catalogue.fetch)
        self.assertTrue(all(row["stock"] is True for row in rows))
        return [row["url"].rsplit("/", 1)[1] for row in rows]

    def test_one_page_per_visit_wraps_and_keeps_server_width(self):
        self.assertEqual(self.visit(), ["item-0", "item-1"])
        self.assertEqual(self.catalogue.calls, [(1, LDXP_PAGE_SIZE)])
        self.assertEqual(self.seed["next_page_size"], 2)
        self.assertEqual(self.visit(), ["item-2", "item-3"])
        self.assertEqual(self.visit(), ["item-4"])
        self.assertEqual(self.visit(), ["item-0", "item-1"])
        self.assertEqual(self.catalogue.calls, [(1, LDXP_PAGE_SIZE), (2, 2), (3, 2), (1, LDXP_PAGE_SIZE)])

    def test_old_cursor_is_resumed_and_out_of_range_wraps(self):
        self.seed.update(next_page=7, next_page_size=2)
        self.catalogue.count = 16
        self.assertEqual(self.visit(), ["item-12", "item-13"])
        self.catalogue.count = 1
        self.assertEqual(self.visit(), [])
        self.assertEqual(self.seed["next_page"], 1)
        self.assertEqual(self.visit(), ["item-0"])
        self.assertEqual(self.catalogue.calls, [(7, 2), (8, 2), (1, LDXP_PAGE_SIZE)])

    def test_persisted_forty_item_cursor_finishes_then_a_wider_pass_covers_every_item(self):
        self.catalogue.count = 966
        self.catalogue.page_cap = LDXP_PAGE_SIZE
        self.seed.update(next_page=24, next_page_size=40)
        self.assertEqual(self.visit(), [f"item-{index}" for index in range(920, 960)])
        self.assertEqual(self.visit(), [f"item-{index}" for index in range(960, 966)])
        self.assertEqual(self.catalogue.calls, [(24, 40), (25, 40)])
        items = []
        while len(self.catalogue.calls) < 12:
            items.extend(self.visit())
        self.assertEqual(items, [f"item-{index}" for index in range(966)])
        self.assertEqual(self.catalogue.calls[2:], [(page, 100) for page in range(1, 11)])
        self.assertEqual(self.seed["next_page"], 1)

    def test_failed_page_keeps_cursor(self):
        self.visit()
        self.catalogue.fail_page = 2
        with self.assertRaisesRegex(RuntimeError, "限流"):
            self.visit()
        self.assertEqual(self.seed["next_page"], 2)
        self.catalogue.fail_page = None
        self.assertEqual(self.visit(), ["item-2", "item-3"])

    def test_lower_page_cap_restarts_with_new_width(self):
        self.visit()
        self.catalogue.page_cap = 1
        self.assertEqual(self.visit(), ["item-1"])
        self.assertEqual(self.seed["next_page"], 1)
        self.assertEqual(self.visit(), ["item-0"])
        self.assertEqual(self.seed["next_page_size"], 1)
        self.assertEqual(self.visit(), ["item-1"])

    def test_without_reported_total_wraps_after_short_page(self):
        self.catalogue.include_total = False
        self.seed.update(next_page=3, next_page_size=2)
        self.assertEqual(self.visit(), ["item-4"])
        self.assertEqual(self.seed["next_page"], 1)

    def test_explicit_rejection_defers_fallback_to_next_visit(self):
        self.catalogue.reject_wide = "每页条数不得超过40"
        with self.assertRaisesRegex(ChainPageSizeRejected, "下轮"):
            self.visit()
        self.assertEqual(self.catalogue.calls, [(1, LDXP_PAGE_SIZE)])
        self.assertEqual(self.seed["ldxp_page_limit"], PAGE_SIZE)
        self.assertEqual(self.visit(), ["item-0", "item-1"])
        self.assertEqual(self.visit(), ["item-2", "item-3"])
        self.assertEqual(self.visit(), ["item-4"])
        self.assertEqual(self.visit(), ["item-0", "item-1"])
        self.assertEqual(self.catalogue.calls[1:], [(1, 40), (2, 2), (3, 2), (1, 40)])

    def test_http_validation_body_is_recognized_but_retry_after_prevents_fallback(self):
        body = gzip.compress(b'{"message":"pageSize exceeds the maximum of 40"}')
        requests = []

        def fetch(url, payload):
            requests.append(payload)
            raise HTTPError(url, 422, "Unprocessable Entity", headers, BytesIO(body))

        headers = {"Content-Encoding": "gzip", "Retry-After": "60"}
        with self.assertRaises(HTTPError):
            discover_shop(self.seed, fetch)
        self.assertNotIn("ldxp_page_limit", self.seed)
        del headers["Retry-After"]
        with self.assertRaises(ChainPageSizeRejected):
            discover_shop(self.seed, fetch)
        self.assertEqual(len(requests), 2)
        self.assertEqual(self.seed["ldxp_page_limit"], 40)

    def test_generic_request_failure_does_not_change_width_or_repeat_request(self):
        self.catalogue.reject_wide = "pageSize 请求太频繁，已超过限流范围，请稍后再试"
        original = dict(self.seed)
        with self.assertRaises(ValueError) as reported:
            self.visit()
        self.assertNotIsInstance(reported.exception, ChainPageSizeRejected)
        self.assertEqual(self.seed, original)
        self.assertEqual(self.catalogue.calls, [(1, LDXP_PAGE_SIZE)])

    def test_fallback_is_saved_as_a_failure_and_survives_reopening(self):
        from monitor_core import Monitor

        for portable in (False, True):
            with self.subTest(portable=portable), TemporaryDirectory() as folder:
                path = Path(folder)
                url = self.seed["url"]
                self.catalogue.calls.clear()
                self.catalogue.reject_wide = "pageSize invalid, maximum is 40"
                personal = path / "常用店铺.json" if portable else None
                if personal is not None:
                    personal.write_text(json.dumps({"shops": [{"url": url, "name": "测试店铺"}]}), encoding="utf-8")

                def instance():
                    defaults = () if portable else (("测试店铺", url),)
                    return Monitor(path, self.catalogue.fetch, starter_shops=defaults, shop_list=personal)

                with patch("monitor_core.fetch_priceai", return_value=([], [], [])), patch(
                        "monitor_core.fetch_pricememo", return_value=([], [], [])):
                    monitor = instance()
                    monitor.refresh()
                    failure = next(row["message"] for row in monitor.statuses() if row["name"] == "测试店铺")
                    self.assertIn("读取失败", failure)
                    self.assertIn("下轮", failure)
                    self.assertFalse(monitor.latest_round()[1])
                    monitor.close()
                    restarted = instance()
                    restarted.refresh()
                    self.assertEqual(self.catalogue.calls, [(1, 100), (1, 40)])
                    self.assertEqual(len(restarted.latest_round()[1]), 2)
                    restarted.close()

    def test_catfk_still_reads_all_pages_in_one_visit(self):
        self.seed["url"] = "https://catfk.com/shop/test-store"
        self.assertEqual(self.visit(), [f"item-{index}" for index in range(5)])
        self.assertEqual(self.catalogue.calls, [(1, 40), (2, 2), (3, 2)])


if __name__ == "__main__":
    unittest.main()
