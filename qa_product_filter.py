"""Exercise automatic product exclusion and manual blocks through completed scans."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import mail_delivery
from monitor_core import PRICEAI, STORE
from qa_features import Fixture, PRODUCTS, item
from shop_catalog import product_key


SCREENSHOT_TITLE = "【美国专线】OpenAI Plus/Codex 接马｜美国号码短信验证码｜页面手动取号"
SCREENSHOT_URL = "https://wzyp.cn/item/zrias9"
UNVERIFIED_ACCOUNT = "UPI 手搓plus 带账密2FA 未接🐴 默认日抛"
ACCOUNT_WITH_PHONE_CHECK = "域名邮箱plus成品号，质保首登，支持登录网页，支持登录codex需验证手机号登录"
DAILY = "ChatGPT Plus 独享成品｜下单后可用10小时"
LONGER = "ChatGPT Plus 独享成品｜下单后可用20小时"


class ProductFilterTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.fixture = Fixture(Path(directory))
        self.monitor = self.fixture.build()
        self.addCleanup(lambda: self.monitor.close())

    def sample(self, minute):
        with patch.object(self.monitor, "_schedule_email"):
            self.fixture.refresh(self.monitor, minute)

    def set_catalogue(self, store_rows):
        self.fixture.store_rows = store_rows
        self.fixture.aggregate_rows = [
            dict(row, url="https://16688.store/goods/" + row["url"].split("/")[-1].lower() + "?utm_source=priceai")
            for row in store_rows
        ]

    def mail_fixture(self):
        smtp = Mock()
        smtp.send_message.return_value = {}
        self.enterContext(patch("mail_delivery.smtplib.SMTP_SSL", return_value=smtp))
        self.monitor.set_email_preferences("buyer@example.invalid", "alerts@example.invalid",
                                           "smtp.example.invalid", 465, "ssl", True, "fixture-password")
        return smtp

    def deliver(self):
        mail_delivery.deliver_pending(self.monitor.connect, self.monitor.clock)

    def quote_identities(self, rows):
        return {(product_key(row["url"]), row.get("variant", ""), row["source"]) for row in rows}

    def latest_identities(self):
        return self.quote_identities(self.monitor.latest_round()[1])

    def assert_amounts(self, metric, values, tier=4):
        self.assertEqual([point["value"] for point in self.monitor.trend(tier, metric)], values)

    def test_screenshot_service_is_excluded_and_real_accounts_with_phone_requirements_remain(self):
        screenshot = dict(item("G9101", 2.01, title=SCREENSHOT_TITLE), shop="鹰鹰小铺")
        screenshot["url"] = SCREENSHOT_URL
        code_only = item("G9102", 2, title="5x Team 头车｜只卖短信验证码｜页面手动取号")
        real_account = item("G9103", 6, title=UNVERIFIED_ACCOUNT)
        real_with_phone_check = item("G9104", 7, title=ACCOUNT_WITH_PHONE_CHECK)
        timed_plus = item("G9105", 8, title=DAILY)
        genuine_car = item("G9106", 9, tier=1, title="5x Team 头车 上车后可用5小时｜登录需验证手机号")
        self.set_catalogue([screenshot, code_only, real_account, real_with_phone_check, timed_plus, genuine_car])
        self.fixture.aggregate_rows[0] = dict(screenshot, url=screenshot["url"] + "?utm_source=priceai",
                                              context="chatgpt-plus")
        self.sample(0)

        expected = {(PRODUCTS + key, "", source)
                    for key in ("G9103", "G9104", "G9105", "G9106") for source in (PRICEAI, STORE)}
        self.assertEqual(self.latest_identities(), expected)
        self.assertEqual(self.quote_identities(self.monitor.latest()), expected)
        self.assertEqual({product_key(row["url"]) for row in self.monitor.saved_history()},
                         {PRODUCTS + key for key in ("G9103", "G9104", "G9105", "G9106")})
        self.assert_amounts("total", ["6.00"])
        self.assert_amounts("hourly", ["0.80"])
        self.assert_amounts("total", ["9.00"], tier=1)
        self.assertCountEqual([row["url"] for row in self.fixture.notifications],
                              [PRODUCTS + key for key in ("G9103", "G9104", "G9105", "G9106")])

    def test_original_verification_service_suppresses_only_its_aggregate_sku(self):
        code = item("G9120", 2.01, title=SCREENSHOT_TITLE, variant="daily")
        sibling = item("G9120", 8, title=DAILY, variant="monthly")
        self.set_catalogue([code, sibling])
        self.fixture.aggregate_rows[0]["title"] = "ChatGPT Plus 会员"
        self.sample(0)
        self.assertEqual(self.latest_identities(),
                         {(PRODUCTS + "G9120", "monthly", source) for source in (PRICEAI, STORE)})
        self.assert_amounts("total", ["8.00"])
        self.assertEqual([row["price"] for row in self.fixture.notifications], ["8.00"])

        # A later original catalogue can confirm that the same SKU is genuine.
        genuine = item("G9120", 5, title=DAILY, variant="daily")
        self.set_catalogue([genuine, sibling])
        self.sample(5)
        self.assertEqual({key[1] for key in self.latest_identities()}, {"daily", "monthly"})
        self.assert_amounts("total", ["8.00", "5.00"])
        self.assertEqual([sample["price"] for sample in self.monitor.saved_history() if sample["variant"] == "daily"],
                         ["5.00", "5.00"])

    def test_upgrade_replaces_a_disguised_code_service_with_the_same_round_runner_up(self):
        service = "【Codex】【单次】codex plus全球接马 高成功率 cdk发货 1分钟重置100%成功"
        self.set_catalogue([item("G9121", 4.5, title=DAILY)])
        self.sample(0)
        with self.monitor.connect() as db:
            db.execute("PRAGMA user_version=2")
            db.execute("UPDATE market_minimums SET value='2.50',title=?,url=? WHERE tier=4 AND metric='total'",
                       (service, PRODUCTS + "G9122"))
            db.execute("UPDATE offers SET title=? WHERE source=?", (service, PRICEAI))
        self.monitor.close()
        self.monitor = self.fixture.build()
        self.assert_amounts("total", ["4.50"])
        self.assertEqual([row["source"] for row in self.monitor.saved_history()], [STORE])
        self.assertEqual([row["source"] for row in self.monitor.latest_round()[1]], [STORE])

    def test_original_detail_rejects_aggregate_with_a_different_title(self):
        quote = item("G9130", 2.01, title="ChatGPT Plus 会员")
        self.fixture.aggregate_rows = [quote]
        self.fixture.details["G9130"] = {"goods_no": "G9130", "shop_no": "S101", "name": SCREENSHOT_TITLE}
        self.sample(0)
        self.assertEqual(self.fixture.detail_checks, ["G9130"])
        self.assertEqual(self.monitor.latest_round()[1], [])
        self.assertEqual(self.monitor.saved_history(), [])
        self.assertEqual(self.fixture.notifications, [])

    def test_blocking_one_variant_then_the_whole_link_is_reversible_and_survives_restart(self):
        variant = item("G9201", 6, variant="daily", title=DAILY)
        sibling = item("G9201", 9, variant="long", title=LONGER)
        other = item("G9202", 12, title=DAILY)
        head = item("G9203", 8, tier=1)
        self.set_catalogue([variant, sibling, other, head])
        self.sample(0)
        self.assert_amounts("total", ["6.00"])
        self.assert_amounts("hourly", ["0.45"])
        _, offers = self.monitor.latest_round()
        direct, aggregate = (next(row for row in offers if row["source"] == source and row["variant"] == "daily")
                             for source in (STORE, PRICEAI))
        self.assertNotEqual(direct["url"], aggregate["url"])
        self.assertEqual(product_key(direct["url"]), product_key(aggregate["url"]))
        self.monitor.set_offer_blocked(aggregate, True)
        entries = self.monitor.blocked_offers()
        self.assertEqual([(product_key(row["url"]), row["variant"]) for row in entries],
                         [(PRODUCTS + "G9201", "daily")])
        remaining = {(PRODUCTS + key, variant, source) for source in (PRICEAI, STORE)
                     for key, variant in (("G9201", "long"), ("G9202", ""), ("G9203", ""))}
        self.assertEqual(self.latest_identities(), remaining)
        self.assertEqual(self.quote_identities(self.monitor.latest()), remaining)
        self.assertFalse(self.monitor.history(direct))
        self.assertFalse(self.monitor.history(aggregate))
        self.assertEqual({row["title"] for row in self.monitor.saved_history(search="G9201")}, {LONGER})
        self.assert_amounts("total", ["9.00"])
        self.assert_amounts("hourly", ["0.45"])

        variant["price"] = 4
        self.set_catalogue([variant, sibling, other, head])
        self.sample(5)
        self.assertEqual(self.latest_identities(), remaining)
        self.assert_amounts("total", ["9.00", "9.00"])
        self.assert_amounts("hourly", ["0.45", "0.45"])
        self.assertEqual(len(self.fixture.notifications), 4)
        self.monitor.close()
        self.monitor = self.fixture.build()
        self.assertEqual(self.latest_identities(), remaining)
        self.assertEqual(self.monitor.blocked_offers(), entries)
        self.monitor.set_offer_blocked(entries[0], False)
        self.assertEqual(self.monitor.blocked_offers(), [])
        self.assertEqual([row["total_price"] for row in self.monitor.history(direct)], ["4.00", "6.00"])
        self.assertEqual([row["total_price"] for row in self.monitor.history(aggregate)], ["4.00", "6.00"])
        self.assert_amounts("total", ["6.00", "4.00"])
        self.assert_amounts("hourly", ["0.45", "0.40"])

        self.monitor.set_offer_blocked(dict(direct, variant=""), True)
        self.assertEqual(self.latest_identities(), {key for key in remaining if key[0] != direct["url"]})
        self.assert_amounts("total", ["12.00", "12.00"])
        self.assert_amounts("hourly", ["1.20", "1.20"])
        self.assert_amounts("total", ["8.00", "8.00"], tier=1)
        self.monitor.set_offer_blocked(self.monitor.blocked_offers()[0], False)
        self.assert_amounts("total", ["6.00", "4.00"])

    def test_blocking_after_rows_are_written_in_an_active_scan_never_leaks_into_results(self):
        self.set_catalogue([item("G9301", 6, title=DAILY), item("G9302", 8, title=DAILY)])
        ready = Event()
        finish = Event()
        record = self.monitor._record

        def hold_after_quotes(scope, *args, **kwargs):
            result = record(scope, *args, **kwargs)
            if scope == PRICEAI:
                ready.set()
                self.assertTrue(finish.wait(8))
            return result

        with patch.object(self.monitor, "_record", hold_after_quotes), ThreadPoolExecutor(max_workers=1) as pool:
            scan = pool.submit(self.sample, 0)
            try:
                self.assertTrue(ready.wait(4))
                state, quotes = self.monitor.latest_round()
                self.assertIsNone(state["completed_at"])
                target = next(row for row in quotes if row["url"] == PRODUCTS + "G9301")
                self.monitor.set_offer_blocked(target, True)
                self.assertEqual({key[0] for key in self.latest_identities()}, {PRODUCTS + "G9302"})
            finally:
                finish.set()
            scan.result(timeout=4)

        self.assertEqual({key[0] for key in self.latest_identities()}, {PRODUCTS + "G9302"})
        self.assertEqual({product_key(row["url"]) for row in self.monitor.saved_history()}, {PRODUCTS + "G9302"})
        self.assert_amounts("total", ["8.00"])
        self.assert_amounts("hourly", ["0.80"])
        self.assertCountEqual([row["url"] for row in self.fixture.notifications], [PRODUCTS + "G9302"])
        self.assertCountEqual([row["url"] for row in self.monitor.alerts()], [PRODUCTS + "G9302"])

    def test_legacy_bucket_without_same_round_candidates_stays_empty_until_restored(self):
        self.set_catalogue([item("G9351", 9, title=DAILY), item("G9352", 12, title=DAILY)])
        self.sample(0)
        with self.monitor.connect() as db:
            db.execute("DROP TABLE trend_round_candidates")
            db.execute("ALTER TABLE market_minimums DROP COLUMN variant")
        self.monitor.close()
        self.monitor = self.fixture.build()
        self.assert_amounts("total", ["9.00"])
        self.assert_amounts("hourly", ["0.90"])
        self.monitor.set_offer_blocked(self.fixture.store_rows[0], True)
        self.assert_amounts("total", [])
        self.assert_amounts("hourly", [])
        self.assertEqual({key[0] for key in self.latest_identities()}, {PRODUCTS + "G9352"})

        self.sample(5)
        self.assert_amounts("total", ["12.00"])
        self.assert_amounts("hourly", ["1.20"])
        self.monitor.set_offer_blocked(self.monitor.blocked_offers()[0], False)
        self.assert_amounts("total", ["9.00", "9.00"])
        self.assert_amounts("hourly", ["0.90", "0.90"])

    def test_old_screenshot_minimum_is_hidden_without_changing_valid_hourly_points(self):
        self.set_catalogue([item("G9371", 9, title=DAILY)])
        self.sample(0)
        with self.monitor.connect() as db:
            db.execute("DROP TABLE trend_round_candidates")
            db.execute("ALTER TABLE market_minimums DROP COLUMN variant")
            db.execute("""UPDATE market_minimums SET value='2.01',title=?,url=?,shop='鹰鹰小铺'
                WHERE tier=4 AND metric='total'""", (SCREENSHOT_TITLE, SCREENSHOT_URL))
        self.monitor.close()
        self.monitor = self.fixture.build()
        self.assert_amounts("total", [])
        self.assert_amounts("hourly", ["0.90"])
        self.sample(5)
        self.assert_amounts("total", ["9.00"])
        self.assert_amounts("hourly", ["0.90", "0.90"])

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_blocked_offer_is_removed_from_in_flight_digest_and_its_windows_retry(self):
        smtp = self.mail_fixture()
        blocked = item("G9401", 6, title=DAILY)
        other = item("G9402", 10, title=DAILY)
        self.set_catalogue([blocked, other])
        self.fixture.delivery_results = [(False, "模拟失败")]
        self.sample(0)
        alerts = {row["url"]: row for row in self.monitor.alerts()}
        self.assertIn("模拟失败", alerts[blocked["url"]]["delivery"])
        authenticating = Event()
        resume = Event()

        def hold_login(username, password):
            authenticating.set()
            self.assertTrue(resume.wait(8))

        smtp.login.side_effect = hold_login
        with ThreadPoolExecutor(max_workers=1) as pool:
            mail = pool.submit(self.deliver)
            try:
                self.assertTrue(authenticating.wait(4))
                self.monitor.set_offer_blocked(self.fixture.aggregate_rows[0], True)
            finally:
                resume.set()
            mail.result(timeout=4)
        smtp.send_message.assert_called_once()
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["Subject"], "价格监控到价提醒 · 1 条")
        self.assertNotIn("G9401", message.get_content())
        self.assertIn(other["url"], message.get_content())

        blocked["price"] = 5
        self.set_catalogue([blocked, other])
        self.sample(5)
        self.deliver()
        smtp.send_message.assert_called_once()
        self.assertCountEqual([row["url"] for row in self.fixture.notifications], [blocked["url"], other["url"]])
        alerts = {row["url"]: row for row in self.monitor.alerts()}
        self.assertNotEqual(alerts[blocked["url"]]["delivery"], "已提交 Windows")
        self.assertEqual(alerts[blocked["url"]]["email_delivery"], "邮件已取消")
        self.assertEqual(alerts[other["url"]]["email_delivery"], "SMTP 已接收")
        self.monitor.set_offer_blocked(other, True)
        self.monitor.close()
        self.monitor = self.fixture.build()
        sent = next(row for row in self.monitor.alerts() if row["url"] == other["url"])
        self.assertEqual(sent["delivery"], "已提交 Windows")
        self.assertEqual(sent["email_delivery"], "SMTP 已接收")
        self.sample(10)
        self.deliver()
        smtp.send_message.assert_called_once()
        self.assertCountEqual([row["url"] for row in self.fixture.notifications], [blocked["url"], other["url"]])


if __name__ == "__main__":
    unittest.main()
