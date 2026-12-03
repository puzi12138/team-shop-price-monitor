"""Offline coverage for advancing one LDXP catalogue page per visit."""

import json
import unittest

from shop_catalog import discover_shop


class Catalogue:
    def __init__(self, count=5):
        self.count = count
        self.page_cap = 2
        self.include_total = True
        self.fail_page = None
        self.calls = []

    def fetch(self, url, data):
        assert url.endswith("/shopApi/Shop/goodsList"), url
        assert data["token"] == "test-store", data
        page, requested = data["current"], data["pageSize"]
        self.calls.append((page, requested))
        if page == self.fail_page:
            raise RuntimeError("店铺目录暂时限流")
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
        self.assertEqual(self.catalogue.calls, [(1, 40)])
        self.assertEqual(self.seed["next_page_size"], 2)
        self.assertEqual(self.visit(), ["item-2", "item-3"])
        self.assertEqual(self.visit(), ["item-4"])
        self.assertEqual(self.visit(), ["item-0", "item-1"])
        self.assertEqual(self.catalogue.calls, [(1, 40), (2, 2), (3, 2), (1, 40)])

    def test_old_cursor_is_resumed_and_out_of_range_wraps(self):
        self.seed.update(next_page=7, next_page_size=2)
        self.catalogue.count = 16
        self.assertEqual(self.visit(), ["item-12", "item-13"])
        self.catalogue.count = 1
        self.assertEqual(self.visit(), [])
        self.assertEqual(self.seed["next_page"], 1)
        self.assertEqual(self.visit(), ["item-0"])
        self.assertEqual(self.catalogue.calls, [(7, 2), (8, 2), (1, 40)])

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

    def test_catfk_still_reads_all_pages_in_one_visit(self):
        self.seed["url"] = "https://catfk.com/shop/test-store"
        self.assertEqual(self.visit(), [f"item-{index}" for index in range(5)])
        self.assertEqual(self.catalogue.calls, [(1, 40), (2, 2), (3, 2)])


if __name__ == "__main__":
    unittest.main()
