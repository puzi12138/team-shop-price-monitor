"""Follow offers beyond row 40 through a 100-item Chain catalogue scan."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import mail_delivery
from monitor_core import Monitor, STORE
from qa_chain_pages import Catalogue
from qa_features import EPOCH
from qa_product_filter import SCREENSHOT_TITLE


BASE = "https://wzyp.cn"
SHOP = BASE + "/shop/test-store"
ENDPOINT = BASE + "/shopApi/Shop/goodsList"
PRODUCT = BASE + "/item/item-"
SECOND_CAR = "10x Team 二车｜上车后可用5小时"
PLUS = "ChatGPT Plus 独享成品｜下单后可用10小时"


class WideCatalogueRoundTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows desktop and user DPAPI")
    def test_tail_of_wide_page_supplies_only_valid_low_prices_and_alerts(self):
        catalogue = Catalogue(count=105)
        catalogue.page_cap = 100
        products = {
            "item-0": (SECOND_CAR, 24, 3),
            "item-40": (SECOND_CAR, 8.50, 3),
            "item-52": (SCREENSHOT_TITLE, 2.01, 3),
            "item-67": (SECOND_CAR, 2, 0),
            "item-81": (PLUS, 1, 3),
            "item-99": (PLUS, 12, 3),
            "item-100": (SECOND_CAR, .50, 3),
        }

        def fetch(url, data=None):
            self.assertEqual(url, ENDPOINT)
            _, content_type, body = catalogue.fetch(url, data)
            payload = json.loads(body)
            for product in payload["data"]["list"]:
                title, price, stock = products.get(product["goods_key"], ("非监控商品", 33, 3))
                product.update(name=title, price=price, extend={"stock_count": stock})
            return url, content_type, json.dumps(payload, ensure_ascii=False).encode()

        windows = Mock(return_value=(True, "模拟 Windows 已接收"))
        smtp = Mock()
        smtp.send_message.return_value = {}
        directory = self.enterContext(TemporaryDirectory())
        monitor = Monitor(Path(directory), fetch=fetch, starter_shops=(("链动测试店", SHOP),),
                          notifier=windows, clock=lambda: EPOCH)
        self.addCleanup(monitor.close)
        monitor.set_email_preferences("buyer@example.invalid", "monitor@example.invalid",
                                      "smtp.example.invalid", 465, "ssl", True, "fixture-password")
        monitor.set_offer_blocked({"url": PRODUCT + "81", "title": PLUS, "tier": 4}, True)
        with (patch("monitor_core.fetch_priceai", return_value=([], [], [])),
              patch("monitor_core.fetch_pricememo", return_value=([], [], [])),
              patch.object(monitor, "_schedule_email"),
              patch("mail_delivery.smtplib.SMTP_SSL", return_value=smtp) as transport):
            monitor.refresh()
            mail_delivery.deliver_pending(monitor.connect, monitor.clock)

        self.assertEqual(catalogue.calls, [(1, 100)])
        state, rows = monitor.latest_round()
        self.assertIsNotNone(state["completed_at"])
        self.assertEqual({(row["url"], row["source"], row["stock"]) for row in rows},
                         {(PRODUCT + str(index), STORE, index != 67) for index in (0, 40, 67, 99)})
        for tier, index, total, hourly in ((2, 40, "8.50", "1.70"), (4, 99, "12.00", "1.20")):
            for metric, value in (("total", total), ("hourly", hourly)):
                with self.subTest(tier=tier, metric=metric):
                    points = monitor.trend(tier, metric)
                    self.assertEqual([(point["url"], point["value"]) for point in points],
                                     [(PRODUCT + str(index), value)])

        expected = {PRODUCT + "40", PRODUCT + "99"}
        self.assertCountEqual([call.args[0]["url"] for call in windows.call_args_list], expected)
        self.assertCountEqual([row["url"] for row in monitor.alerts()], expected)
        transport.assert_called_once()
        smtp.send_message.assert_called_once()
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["Subject"], "价格监控到价提醒 · 2 条")
        body = message.get_content()
        self.assertCountEqual([line.strip() for line in body.splitlines() if PRODUCT in line], expected)
        self.assertIn("¥8.50", body)
        self.assertIn("¥12.00", body)


if __name__ == "__main__":
    unittest.main()
