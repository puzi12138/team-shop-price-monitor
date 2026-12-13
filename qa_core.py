"""Offline end-to-end acceptance check for the desktop monitor's data paths."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import monitor_core
import price_source
from catalog_rules import PLUS_TIER, tier_for
from public_fetch import PublicFetch, public_url, retry_after
from shop_catalog import discover_shop


BASE = "https://www.16688.com.cn"
DATA = "https://data.priceai.cc"
TITLE = "5x Team 三车｜过夜｜首登质保"


def catalog_item(seller, goods, name=TITLE, price=12.5, stock=1):
    return {
        "shop_no": seller, "goods_no": goods, "name": name, "price": price,
        "stock_available_quantity": stock, "stock_available_status": "in" if stock else "out",
        "limit_quantity": 1, "create_time": datetime.now(timezone.utc).timestamp(),
    }


class Fixture:
    def __init__(self):
        self.round = 1
        self.moment = datetime.now(timezone.utc) - timedelta(minutes=10)
        self.shop_calls = []
        self.events = []

    @property
    def now(self):
        return self.moment + timedelta(minutes=self.round)

    @property
    def snapshot_id(self):
        return "integration-check-" + str(min(self.round, 2))

    def source_offer(self, seller, goods, title, price, stocked=True):
        return {
            "title": title, "price": price, "currency": "CNY", "url": f"{BASE}/goods/{goods}",
            "source_id": f"16688-{seller.lower()}", "source_store_name": seller,
            "effective_status": "available" if stocked else "unavailable",
            "verified_at": (self.moment + timedelta(minutes=min(self.round, 2))).isoformat(),
        }

    def fetch(self, url, payload=None):
        if url == DATA + "/latest.json":
            data = {
                "schema_version": "price-radar.v1", "snapshot_id": self.snapshot_id,
                "generated_at": self.now.isoformat(),
                "snapshot_url": DATA + "/v1/snapshots/" + self.snapshot_id + ".json",
            }
        elif url.startswith(DATA + "/v1/snapshots/"):
            quote = self.source_offer("S101", "G1001", TITLE, 14.5) if self.round > 1 else (
                self.source_offer("S101", "G1010", "标准席位", 3.5)
            )
            data = {"schema_version": "price-radar.v1", "snapshot_id": self.snapshot_id, "products": [{
                "slug": "chatgpt-team-business", "snapshot_generated_at": self.now.isoformat(),
                "top_offers": [quote, self.source_offer("S202", "G2010", "试用资格号", 4.5),
                               self.source_offer("S404", "G4010", "试用资格号", 4.75)],
                "presets": [],
            }]}
        elif url == BASE + "/shopApi/goods/list":
            seller = payload.get("shop_no")
            self.shop_calls.append(seller)
            if seller == "S101":
                items = [catalog_item("S101", "G1001", price=12.5 if self.round == 1 else 11.5)]
                if self.round <= 2:
                    items.append(catalog_item("S101", "G1002", "10x Team 第二轮", 11))
            elif seller == "S202":
                if self.round == 3:
                    raise RuntimeError("测试店铺故障")
                items = [catalog_item("S202", "G2001", price=15, stock=0)]
            elif seller == "S303":
                items = [catalog_item("S303", "G3001", price=17)]
            elif seller == "S404":
                items = [catalog_item("S404", "G4001", price=18)]
            else:
                raise AssertionError(f"Unregistered shop {seller}")
            data = {"code": 1, "data": {"list": items}}
        else:
            raise AssertionError(f"Unexpected URL {urlsplit(url).path}")
        return url, "application/json", json.dumps(data, ensure_ascii=False).encode("utf-8")


class MonitorAcceptance(unittest.TestCase):
    def test_original_plus_catalogue_preserves_price_stock_and_purchase_quantity(self):
        daily = catalog_item("S101", "G1003", "ChatGPT Plus 日抛成品号", 6, 1)
        daily.pop("create_time")
        monthly = dict(daily, goods_no="G1004", name="【官方直充】G_PT Plus 月卡", price=99, limit_quantity=2)

        def fetch(url, payload):
            self.assertEqual(url, BASE + "/shopApi/goods/list")
            self.assertEqual(payload["shop_no"], "S101")
            data = {"code": 1, "data": {"list": [daily, monthly]}}
            return url, "application/json", json.dumps(data).encode()

        rows, _ = discover_shop({"url": BASE + "/shop/S101"}, fetch)
        self.assertEqual([tier_for(row["title"]) for row in rows], [PLUS_TIER, PLUS_TIER])
        self.assertEqual([(row["price"], row["min_order_quantity"], row["stock"]) for row in rows],
                         [(6, 1, True), (99, 2, False)])

    def test_price_discovery_rounds_history_and_saved_shops(self):
        fixture = Fixture()
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as scratch:
            path = Path(scratch)
            monitor = monitor_core.Monitor(path, fixture.fetch, starter_shops=(), clock=lambda: fixture.now)
            monitor.set_platform_16688_enabled(True)

            def refresh():
                with patch.object(monitor_core, "fetch_pricememo", return_value=([], [], [])):
                    monitor.refresh(fixture.events.append)
                return {(row["source"], row["url"].rsplit("/", 1)[-1]): row
                        for row in monitor.latest()}

            self.assertEqual(monitor.shops(), [])
            with patch.object(price_source, "datetime", wraps=datetime) as clock:
                def set_round(number):
                    fixture.round = number
                    clock.now.return_value = fixture.now

                set_round(1)
                rows = refresh()
                self.assertEqual(set(fixture.shop_calls), {"S101", "S202", "S404"})
                self.assertTrue(all(key[0] == "店铺" for key in rows))
                self.assertEqual(rows["店铺", "G1001"]["title"], rows["店铺", "G2001"]["title"])
                self.assertEqual(rows["店铺", "G1001"]["tier"], 3)
                self.assertEqual(rows["店铺", "G1002"]["tier"], 2)
                self.assertEqual(rows["店铺", "G1001"]["price"], "12.50")
                self.assertEqual(rows["店铺", "G2001"]["price"], "15.00")
                self.assertIs(rows["店铺", "G1001"]["stock"], True)
                self.assertIs(rows["店铺", "G2001"]["stock"], False)

                set_round(2)
                rows = refresh()
                self.assertNotEqual(rows["店铺", "G1001"]["id"], rows["PriceAI", "G1001"]["id"])
                self.assertEqual(rows["PriceAI", "G1001"]["price"], "14.50")
                self.assertEqual(rows["店铺", "G1001"]["price"], "11.50")
                self.assertEqual(rows["店铺", "G1001"]["change"], "降 1.00")
                self.assertEqual([(h["price"], h["stock"]) for h in monitor.history(rows["店铺", "G1001"])],
                                 [("11.50", True), ("12.50", True)])
                self.assertEqual(len(monitor.history(rows["PriceAI", "G1001"])), 1)

                saved = path / "渠道.html"
                saved.write_text("""
                    <a href="https://www.16688.store/shop/s101/?track=1">重复旧店</a>
                    <a href="http://16688.store/shop/s303/?track=1"><b>第三家</b> 收录今天</a>
                    <a href="https://www.16688.com.cn/shop/S303#page">第三家</a>
                    <a href="https://www.16688.com.cn/goods/G1001">商品</a>
                    <a href="javascript:void(0)">忽略</a>
                """, encoding="utf-8")
                self.assertEqual(monitor.import_shops(saved), 1)
                self.assertEqual(monitor.import_shops(saved), 0)
                self.assertIn({"name": "第三家", "url": BASE + "/shop/S303", "enabled": 1,
                               "origin": "网页导入", "platform_paused": False}, monitor.shops())

                fixture.shop_calls.clear()
                set_round(3)
                rows = refresh()
                self.assertIn("S404", fixture.shop_calls[fixture.shop_calls.index("S202") + 1 :])
                self.assertIn("读取失败", next(s["message"] for s in monitor.statuses() if s["name"] == "S202"))
                self.assertIs(rows["店铺", "G2001"]["stock"], None)
                self.assertIs(rows["店铺", "G1002"]["stock"], None)
                self.assertIn("本轮未核实", rows["店铺", "G1002"]["status"])
                self.assertEqual([h["stock"] for h in monitor.history(rows["店铺", "G2001"])], [False, False])
                self.assertEqual(len(monitor.history(rows["PriceAI", "G1001"])), 1)
                self.assertIs(rows["店铺", "G3001"]["stock"], True)

                monitor.toggle_shop(BASE + "/shop/S101", False)
                monitor = monitor_core.Monitor(
                    path, fixture.fetch, starter_shops=(("默认名称", BASE + "/shop/S101"),),
                    clock=lambda: fixture.now,
                )
                fixture.shop_calls.clear()
                set_round(4)
                rows = refresh()
                self.assertNotIn("S101", fixture.shop_calls)
                self.assertIs(rows["店铺", "G1001"]["stock"], None)
                self.assertIn("店铺已暂停", rows["店铺", "G1001"]["status"])
                self.assertIs(rows["PriceAI", "G1001"]["stock"], True)
                self.assertEqual(len(monitor.history(rows["店铺", "G1001"])), 3)
                self.assertTrue(any("本轮结束" in event for event in fixture.events))

    def test_public_fetch_basic_and_persistent_backoff(self):
        self.assertEqual(public_url("HTTPS://EXAMPLE.COM/shop#fragment"), "https://example.com/shop")
        for url in ("file:///C:/x", "http://localhost/", "http://127.0.0.1/",
                    "https://user:pw@example.com/", "https://example.com:9000/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_url(url)
        self.assertEqual(retry_after("12", 60), 12)
        self.assertEqual(retry_after("invalid", 60), 60)
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as scratch:
            monitor = monitor_core.Monitor(scratch, starter_shops=())
            monitor.delay_host("example.com", datetime.now(timezone.utc).timestamp() + 60)
            restarted = monitor_core.Monitor(scratch, starter_shops=())
            with patch("public_fetch.socket.getaddrinfo", side_effect=AssertionError("No network is expected")):
                with self.assertRaisesRegex(RuntimeError, "暂停请求"):
                    PublicFetch(restarted.cooldown, restarted.delay_host).check("https://example.com/")


if __name__ == "__main__":
    unittest.main(verbosity=2)
