"""Offline acceptance checks for the PriceMemo aggregator source."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import monitor_core


CATALOGUE = "https://wzyp.cn/shopApi/Shop/goodsList"
DETAIL = "https://wzyp.cn/shopApi/Shop/goodsInfo"
CHAIN_SHOP = "https://wzyp.cn/shop/memo-a1b2"
CHAIN_ITEM = "https://wzyp.cn/item/memo-item"
SIX_SHOP = "https://www.16688.com.cn/shop/S987654"
SIX_ITEM = "https://www.16688.com.cn/goods/G987654"
STAMP = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)
TITLE = "5x Team 二车 上车后5小时踢"


def aggregate_offer(*, price=10, source_id="ldxp-memo-a1b2", url=CHAIN_ITEM,
                    shop_url=CHAIN_SHOP, shop="Memo原店"):
    return {
        "title": TITLE, "url": url, "price": price, "currency": "CNY", "stock": True,
        "source_time": STAMP.isoformat(), "source_stale": False, "shop": shop,
        "shop_url": shop_url, "source_id": source_id,
    }


def merchant_seed(*, url=CHAIN_SHOP, product_url=CHAIN_ITEM, source_id="ldxp-memo-a1b2"):
    return {"name": "Memo原店", "url": url, "product_url": product_url, "source_id": source_id}


class PriceMemoFixture:
    def __init__(self, path):
        self.path = Path(path)
        self.moment = STAMP.astimezone(monitor_core.BEIJING)
        self.catalogue_has_item = True
        self.detail_available = True
        self.store_price = 12
        self.requests = []
        self.notifications = []

    def notify(self, event):
        self.notifications.append(dict(event))
        return True, "已提交 Windows"

    def build(self):
        return monitor_core.Monitor(
            self.path, fetch=self.transport, starter_shops=(),
            notifier=self.notify, clock=lambda: self.moment,
        )

    def transport(self, url, payload=None):
        self.requests.append(url)
        item = {"goods_key": "memo-item", "name": TITLE, "price": self.store_price,
                "user": {"token": "memo-a1b2", "nickname": "Memo原店"},
                "extend": {"stock_count": 2}}
        if url == CATALOGUE:
            if payload["token"] != "memo-a1b2":
                raise AssertionError("Unexpected shop")
            products = [item] if self.catalogue_has_item else []
            data = {"list": products, "total": len(products)}
        elif url == DETAIL:
            if not self.detail_available:
                raise OSError("原店不可用")
            data = item
        else:
            raise AssertionError(f"Unexpected fixture request: {url}")
        return url, "application/json", json.dumps({"code": 1, "data": data}).encode("utf-8")

    def refresh(self, monitor, *, memo_rows=(), memo_seeds=(), priceai_rows=(), memo_error=None):
        def read_memo(*args, **kwargs):
            if memo_error is not None:
                raise memo_error
            return [dict(row) for row in memo_rows], [dict(seed) for seed in memo_seeds], []

        priceai = [dict(row) for row in priceai_rows]
        with (patch.object(monitor_core, "fetch_priceai", return_value=(priceai, [], [])),
              patch.object(monitor_core, "fetch_pricememo", side_effect=read_memo)):
            monitor.refresh()

    @staticmethod
    def source_rows(monitor):
        return {(row["source"], row["url"]): row for row in monitor.latest()}


class PriceMemoMonitorTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.fixture = PriceMemoFixture(self.folder)
        self.monitor = self.fixture.build()
        self.addCleanup(self.monitor.close)

    def test_price_memo_discovers_a_merchant_and_checks_the_original_shop(self):
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()])

        self.assertEqual(self.fixture.requests, [CATALOGUE])
        [shop] = self.monitor.shops()
        self.assertEqual((shop["url"], shop["origin"]), (CHAIN_SHOP, "PriceMemo 发现"))
        [sample] = self.monitor.saved_history(source="PriceMemo")
        self.assertEqual((sample["url"], sample["price"]), (CHAIN_ITEM, "10.00"))
        rows = self.fixture.source_rows(self.monitor)
        self.assertIn(("PriceMemo", CHAIN_ITEM), rows)
        self.assertIn(("店铺", CHAIN_ITEM), rows)
        self.assertIs(rows[("店铺", CHAIN_ITEM)]["stock"], True)
        self.assertEqual(rows[("PriceMemo", CHAIN_ITEM)]["price"], "10.00")

    def test_price_memo_and_priceai_same_product_create_one_qualified_minimum(self):
        self.fixture.refresh(
            self.monitor,
            memo_rows=[aggregate_offer(price=10)],
            memo_seeds=[merchant_seed()],
            priceai_rows=[aggregate_offer(price=9, source_id="ldxp-PRICEAI", shop="PriceAI店")],
        )

        self.assertEqual(self.fixture.requests, [CATALOGUE])
        self.assertCountEqual([row["source"] for row in self.monitor.latest_round()[1]],
                              ["PriceAI", "PriceMemo", "店铺"])
        self.assertEqual(len(self.fixture.notifications), 1)
        points = [point for point in self.monitor.trend(2, "total") if point.get("value") not in (None, "")]
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["value"], "12.00")
        with self.monitor.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_alerts").fetchone()[0], 1)

    def test_shared_item_missing_from_catalogue_needs_only_one_detail_request(self):
        self.fixture.catalogue_has_item = False
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()],
                             priceai_rows=[aggregate_offer(price=9)])
        self.assertEqual(self.fixture.requests, [CATALOGUE, DETAIL])
        [point] = self.monitor.trend(2, "total")
        self.assertEqual((point["source"], point["value"]), ("店铺", "12.00"))
        self.assertEqual(len(self.fixture.notifications), 1)

    def test_stale_title_cannot_prevent_the_other_source_from_confirming_the_product(self):
        older = dict(aggregate_offer(), title="Team 二车 旧标题", aggregator="PriceAI")
        current = dict(aggregate_offer(), aggregator="PriceMemo")
        observed = []
        notes = self.monitor._confirm_missing([older, older, current], [merchant_seed()], set(),
                                              observed, self.fixture.transport)
        self.assertEqual(len(notes["PriceAI"]), 1)
        self.assertFalse(notes["PriceMemo"])
        self.assertEqual([row["title"] for row in observed], [TITLE])

    def test_aggregator_without_original_stock_confirmation_stays_out_of_trend_and_alerts(self):
        self.fixture.catalogue_has_item = False
        self.fixture.detail_available = False
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()])

        rows = self.fixture.source_rows(self.monitor)
        self.assertIn(("PriceMemo", CHAIN_ITEM), rows)
        self.assertEqual([point for point in self.monitor.trend(2, "total")
                          if point.get("value") not in (None, "")], [])
        with self.monitor.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM market_alerts").fetchone()[0], 0)

    def test_price_memo_failure_does_not_stop_original_shop_sampling(self):
        self.monitor.set_shop("Memo原店", CHAIN_SHOP)
        self.fixture.refresh(self.monitor, memo_error=RuntimeError("接口不可用"), priceai_rows=[aggregate_offer()])

        rows = self.fixture.source_rows(self.monitor)
        self.assertIn(("店铺", CHAIN_ITEM), rows)
        self.assertIs(rows[("店铺", CHAIN_ITEM)]["stock"], True)
        self.assertIn(("PriceAI", CHAIN_ITEM), rows)
        status = {r["name"]: r["message"] for r in self.monitor.statuses()}
        self.assertIn("接口不可用", status["PriceMemo"])
        self.assertNotIn("接口不可用", status["PriceAI"])

    def test_verified_stock_without_a_list_price_uses_the_matching_memo_price(self):
        self.fixture.store_price = None
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()])
        [point] = self.monitor.trend(2, "total")
        self.assertEqual((point["source"], point["value"]), ("PriceMemo", "10.00"))
        self.assertEqual(len(self.fixture.notifications), 1)

    def test_memo_discovery_preserves_a_paused_saved_shop(self):
        self.monitor.set_shop("自定义名称", CHAIN_SHOP, enabled=False)
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()])
        [shop] = self.monitor.shops()
        self.assertEqual((shop["name"], shop["origin"], shop["enabled"]), ("自定义名称", "手动添加", False))
        self.assertEqual(self.fixture.requests, [])
        self.assertEqual(self.fixture.notifications, [])

    def test_blocking_one_link_applies_to_both_aggregators_and_the_store(self):
        self.monitor.set_offer_blocked(aggregate_offer())
        self.fixture.refresh(self.monitor, memo_rows=[aggregate_offer()], memo_seeds=[merchant_seed()],
                             priceai_rows=[aggregate_offer(price=9)])
        self.assertEqual(self.monitor.latest_round()[1], [])
        self.assertEqual(self.monitor.saved_history(source="PriceMemo"), [])
        self.assertFalse(any(point.get("value") for point in self.monitor.trend(2, "total")))
        self.assertEqual(self.fixture.notifications, [])

    def test_16688_price_memo_rows_are_ignored_while_the_platform_is_paused(self):
        row = aggregate_offer(source_id="16688-S987654", url=SIX_ITEM, shop_url=SIX_SHOP)
        seed = merchant_seed(url=SIX_SHOP, product_url=SIX_ITEM, source_id="16688-S987654")
        self.fixture.refresh(self.monitor, memo_rows=[row], memo_seeds=[seed])

        self.assertEqual(self.fixture.requests, [])
        self.assertNotIn(("PriceMemo", SIX_ITEM), self.fixture.source_rows(self.monitor))
        self.assertNotIn(("店铺", SIX_ITEM), self.fixture.source_rows(self.monitor))


if __name__ == "__main__":
    unittest.main(verbosity=2)
