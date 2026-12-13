"""Exercise email preferences and the outbox without submitting real mail."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import re
import smtplib
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import mail_delivery
import market_metrics
from monitor_core import PRICEAI
from qa_features import Fixture, PRODUCTS, SHOP, item


RECIPIENT = "recipient@example.net"
SENDER = "sender@example.net"
SECRET = "fixture-app-password"


class EmailDeliveryTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.fixture = Fixture(Path(scratch))
        self.monitor = self.fixture.build()
        self.fixture.store_rows = [item("G8101", 12, title="二车 上车后5小时踢")]
        self.smtp = Mock()
        self.smtp.send_message.return_value = {}
        self.transport = self.enterContext(patch("mail_delivery.smtplib.SMTP_SSL", return_value=self.smtp))

    def configure(self, *, recipient=RECIPIENT, sender=SENDER, enabled=True, password=SECRET):
        return self.monitor.set_email_preferences(recipient, sender, "mail.example.net", 465, "ssl", enabled, password)

    def sample(self, minutes):
        with patch.object(self.monitor, "_schedule_email"):
            self.fixture.refresh(self.monitor, minutes)

    def deliver(self):
        mail_delivery.deliver_pending(self.monitor.connect, self.monitor.clock)

    def rows(self):
        with self.monitor.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM email_delivery ORDER BY alert_id")]

    def check_digest(self, expected):
        message = self.smtp.send_message.call_args.args[0]
        self.assertEqual(message["To"], RECIPIENT)
        self.assertEqual(message["From"], SENDER)
        self.assertEqual(message["Subject"], f"价格监控到价提醒 · {len(expected)} 条")
        body = message.get_content()
        self.assertCountEqual(re.findall(re.escape(PRODUCTS) + r"G\d+", body),
                              [PRODUCTS + product for product in expected])
        return body

    def test_disabled_prefill_can_save_recipient_without_sender_or_credentials(self):
        self.assertFalse(self.monitor.email_preferences()["enabled"])
        settings = self.configure(sender="", enabled=False, password=None)
        self.assertEqual(settings["recipient"], RECIPIENT)
        self.assertEqual(settings["sender"], "")
        self.assertFalse(settings["enabled"])
        self.assertFalse(settings["has_secret"])
        self.monitor = self.fixture.build()
        self.assertEqual(self.monitor.email_preferences(), settings)
        self.assertFalse(self.monitor.test_email()[0])
        with self.assertRaises(ValueError):
            self.configure(password=None)
        for address in ("missingdomain@", "<first@example.net>", "one@example.net,two@example.net",
                        "normal@example.net\r\nBCC:other@example.net"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.configure(recipient=address, sender="", enabled=False, password=None)
        self.sample(0)
        self.deliver()
        self.assertEqual(len(self.fixture.notifications), 1)
        self.assertFalse(self.rows())
        self.transport.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_dpapi_round_trip_persists_only_ciphertext_and_test_uses_saved_settings(self):
        saved = self.configure(enabled=False)
        self.assertTrue(saved["has_secret"])
        self.assertNotIn("secret", saved)
        self.assertNotIn("password", saved)
        with self.monitor.connect() as db:
            secret = db.execute("SELECT secret FROM email_preferences WHERE id=1").fetchone()[0]
        self.assertNotIn(SECRET.encode("utf-8"), secret)
        self.assertEqual(mail_delivery._dpapi(False, secret), SECRET.encode("utf-8"))
        self.monitor = self.fixture.build()
        self.assertEqual(self.monitor.email_preferences(), saved)
        self.assertEqual(self.monitor.test_email(), (True, "SMTP 服务器已接收测试邮件"))
        self.smtp.login.assert_called_once_with(SENDER, SECRET)
        message = self.smtp.send_message.call_args.args[0]
        self.assertEqual(message["To"], RECIPIENT)
        self.assertIn("价格监控测试邮件", message["Subject"])
        changed = self.configure(sender="different@example.net", enabled=False, password=None)
        self.assertFalse(changed["has_secret"])

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_enabling_mail_rechecks_current_price_without_replaying_windows_or_missing_products(self):
        unavailable = item("G8102", 11, title="三车 上车后5小时踢")
        self.fixture.store_rows.append(unavailable)
        self.sample(0)
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(len(self.monitor.alerts()), 2)
        self.configure()
        self.fixture.store_rows.remove(unavailable)
        self.sample(5)
        self.deliver()
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(self.smtp.send_message.call_count, 1)
        current = self.monitor.alerts()[0]
        self.assertEqual(current["reason"], "邮件启用后首次核实")
        self.assertEqual(current["delivery"], "仅邮件")
        self.assertEqual(current["email_delivery"], "SMTP 已接收")
        self.check_digest(["G8101"])
        self.monitor = self.fixture.build()
        self.sample(10)
        self.deliver()
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(self.smtp.send_message.call_count, 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_one_digest_lists_every_new_qualifying_quote_in_the_completed_round(self):
        self.configure()
        self.fixture.store_rows = [item("G8301", 7, stock=False), item("G8302", 5, stock=None),
                                   item("G8303", 15)]
        self.sample(0)
        self.deliver()
        self.transport.assert_not_called()
        self.assertEqual(self.fixture.notifications, [])

        in_stock = [
            item("G8311", 13, tier=1),
            item("G8312", 5.75, quantity=2),
            item("G8313", 12),
            item("G8314", 10.5, tier=3),
            item("G8315", 14.5, title="ChatGPT Plus 充值"),
        ]
        for position, row in enumerate(in_stock, 1):
            row["shop"] = f"测试店铺 {position}"
        self.fixture.store_rows.extend(in_stock)
        self.sample(5)
        self.deliver()
        self.transport.assert_called_once()
        self.smtp.send_message.assert_called_once()
        body = self.check_digest(["G8311", "G8312", "G8313", "G8314", "G8315"])
        for text in ("头车", "二车", "三车", "Plus", "起购总价", "店铺",
                     "¥13.00", "¥11.50", "¥12.00", "¥10.50", "¥14.50",
                     "首次低于", "北京时间", "2026-12-03 11:05"):
            self.assertIn(text, body)
        for row in in_stock:
            self.assertIn(row["title"], body)
            self.assertIn(row["shop"], body)
        self.assertCountEqual([event["url"] for event in self.fixture.notifications],
                              [row["url"] for row in in_stock])
        self.assertTrue(all(alert["email_delivery"] == "SMTP 已接收" for alert in self.monitor.alerts()))

        self.deliver()
        self.sample(10)
        self.deliver()
        self.smtp.send_message.assert_called_once()
        self.assertEqual(len(self.fixture.notifications), len(in_stock))

        in_stock[-1]["price"] = 12.5
        self.fixture.store_rows.append(item("G8316", 13))
        self.sample(15)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 2)
        body = self.check_digest(["G8315", "G8316"])
        self.assertIn("降价", body)
        self.assertIn("¥12.50", body)

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_email_failure_retries_only_fresh_same_quote_after_windows_accepts(self):
        self.configure()
        self.fixture.store_rows.append(item("G8104", 11, tier=3))
        self.smtp.send_message.side_effect = [smtplib.SMTPDataError(451, b"untrusted text"), {}]
        self.sample(0)
        self.deliver()
        self.smtp.send_message.assert_called_once()
        self.check_digest(["G8101", "G8104"])
        self.assertEqual(self.monitor.alerts()[0]["delivery"], "已提交 Windows")
        self.assertEqual(self.monitor.alerts()[0]["email_delivery"], "邮件待核实")
        self.assertEqual(self.monitor.email_status()["last_error"], "SMTP 暂未接收邮件")
        self.assertNotIn("untrusted text", self.monitor.alerts()[0]["email_error"])
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        for row in self.fixture.store_rows:
            row["stock"] = None
        self.sample(5)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.fixture.store_rows[0]["stock"] = True
        self.fixture.store_rows.append(item("G8103", 12, title="ChatGPT Plus 充值"))
        self.monitor = self.fixture.build()
        self.sample(10)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 2)
        self.check_digest(["G8101", "G8103"])
        self.assertEqual(len(self.fixture.notifications), 3)
        self.assertEqual([(row["attempts"], row["state"]) for row in self.rows()],
                         [(2, "sent"), (1, "pending"), (1, "sent")])
        self.assertEqual(self.monitor.email_status()["last_success"], "2026-12-03 11:10:00")
        self.assertEqual(self.monitor.email_status()["last_error"], "")

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_email_success_independent_of_windows_retry(self):
        self.configure()
        self.fixture.delivery_results = [(False, "Windows 模拟失败")]
        self.sample(0)
        self.deliver()
        self.assertEqual(self.monitor.alerts()[0]["email_delivery"], "SMTP 已接收")
        self.assertIn("Windows 模拟失败", self.monitor.alerts()[0]["delivery"])
        self.sample(5)
        self.deliver()
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.assertEqual(self.monitor.alerts()[0]["delivery"], "已提交 Windows")

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_category_rule_changes_cancel_only_matching_pending_emails(self):
        self.configure()
        self.fixture.store_rows = [
            item("G8201", 12, tier=1), item("G8202", 13), item("G8203", 12, tier=3),
            item("G8204", 30, title="ChatGPT Plus 充值"),
        ]
        self.monitor.set_alert_preferences_by_tier({4: {"threshold": "31", "inclusive": False, "enabled": True}})
        self.sample(0)
        self.assertEqual(len(self.rows()), 4)
        self.monitor.set_alert_preferences_by_tier({
            2: {"threshold": "13", "inclusive": False, "enabled": True},
            3: {"threshold": "15", "inclusive": False, "enabled": False},
        })
        self.deliver()
        self.smtp.send_message.assert_called_once()
        self.check_digest(["G8201", "G8204"])
        self.assertEqual(self.monitor.alerts(2)[0]["email_delivery"], "邮件已取消")
        self.assertEqual(self.monitor.alerts(3)[0]["email_delivery"], "邮件已取消")

        self.monitor.set_alert_preferences_by_tier({2: {"threshold": "13", "inclusive": True, "enabled": True}})
        self.sample(5)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 2)
        self.check_digest(["G8202"])

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_concurrent_delivery_calls_send_one_digest_and_recheck_a_partially_paused_batch(self):
        self.configure()
        self.fixture.store_rows.extend([item("G8401", 8, tier=3),
                                        item("G8402", 10, title="ChatGPT Plus 充值")])
        self.sample(0)
        authenticating = Event()
        resume = Event()

        def hold_first_login(username, password):
            authenticating.set()
            self.assertTrue(resume.wait(8))

        self.smtp.login.side_effect = hold_first_login
        with ThreadPoolExecutor(max_workers=2) as workers:
            original = workers.submit(self.deliver)
            try:
                self.assertTrue(authenticating.wait(4))
                competing = workers.submit(self.deliver)
                competing.result(timeout=4)
                self.transport.assert_called_once()
                self.monitor.set_alert_preferences_by_tier({
                    2: {"threshold": "15", "inclusive": False, "enabled": False},
                })
            finally:
                resume.set()
            original.result(timeout=4)
        self.smtp.send_message.assert_called_once()
        self.check_digest(["G8401", "G8402"])
        self.assertEqual(self.monitor.alerts(2)[0]["email_delivery"], "邮件已取消")
        self.assertEqual(self.monitor.alerts(3)[0]["email_delivery"], "SMTP 已接收")
        self.assertEqual(self.monitor.alerts(4)[0]["email_delivery"], "SMTP 已接收")

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_restart_keeps_legacy_delivery_records_and_retries_only_pending_current_quotes(self):
        self.configure()
        self.fixture.store_rows = [item("G8501", 9, tier=1), item("G8502", 10),
                                   item("G8503", 11, tier=3), item("G8504", 12, title="ChatGPT Plus 充值"),
                                   item("G8505", 13, tier=1)]
        self.sample(0)
        states = {"G8501": "sent", "G8502": "unknown", "G8503": "pending", "G8504": "sending"}
        attempted_at = self.fixture.moment.timestamp()
        alerts = self.monitor.alerts()
        with self.monitor.connect() as db:
            # Restore the pre-digest schema and use its actual persisted states.
            db.execute("DROP INDEX email_delivery_attempted_round")
            db.execute("ALTER TABLE email_delivery DROP COLUMN inventory_offer_id")
            db.execute("ALTER TABLE email_delivery DROP COLUMN price_offer_id")
            for alert in alerts:
                state = states.get(alert["url"].removeprefix(PRODUCTS))
                if state is None:
                    continue
                db.execute(
                    """UPDATE email_delivery SET state=?, attempted_round=confirmed_round,
                       attempts=1, last_attempt=?, sent_at=? WHERE alert_id=?""",
                    (state, attempted_at, attempted_at if state == "sent" else None, alert["id"]),
                )
        self.monitor.close()
        self.monitor = self.fixture.build()
        self.assertTrue(all(row["inventory_offer_id"] is None for row in self.rows()))
        self.deliver()
        self.transport.assert_not_called()

        self.fixture.store_rows.append(item("G8506", 13, title="ChatGPT Plus 月卡"))
        self.sample(5)
        self.deliver()
        self.smtp.send_message.assert_called_once()
        self.check_digest(["G8503", "G8505", "G8506"])
        self.assertEqual([(row["state"], row["attempts"]) for row in self.rows()],
                         [("sent", 1), ("unknown", 1), ("sent", 2), ("unknown", 1), ("sent", 1), ("sent", 1)])
        self.assertEqual(len(self.fixture.notifications), 6)

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_newly_completed_round_supersedes_an_unsent_digest(self):
        self.configure()
        self.fixture.store_rows.append(item("G8601", 14, tier=1))
        self.sample(0)
        authenticating = Event()
        resume = Event()

        def hold_first_login(username, password):
            if not authenticating.is_set():
                authenticating.set()
                self.assertTrue(resume.wait(8))

        self.smtp.login.side_effect = hold_first_login
        with ThreadPoolExecutor(max_workers=1) as workers:
            original = workers.submit(self.deliver)
            try:
                self.assertTrue(authenticating.wait(4))
                self.fixture.store_rows[0]["stock"] = False
                self.fixture.store_rows.append(item("G8602", 13, title="ChatGPT Plus 充值"))
                self.sample(5)
                self.smtp.send_message.assert_not_called()
            finally:
                resume.set()
            original.result(timeout=4)
        self.deliver()
        self.smtp.send_message.assert_called_once()
        body = self.check_digest(["G8601", "G8602"])
        self.assertIn("2026-12-03 11:05", body)

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_rechecks_current_store_total_even_if_the_next_round_is_incomplete(self):
        self.configure()
        self.fixture.store_rows.extend([item("G8701", 14, tier=1), item("G8702", 13, tier=3),
                                        item("G8703", 10, title="ChatGPT Plus 充值")])
        stable_fallback = item("G8704", None, tier=1, quantity=2)
        changed_fallback = item("G8705", None, tier=3)
        self.fixture.store_rows.extend((stable_fallback, changed_fallback))
        self.fixture.aggregate_rows = [dict(stable_fallback, price=5), dict(changed_fallback, price=12)]
        self.sample(0)
        authenticating = Event()
        resume_login = Event()
        catalogue_saved = Event()
        complete_round = Event()
        record = self.monitor._record

        def hold_login(username, password):
            authenticating.set()
            self.assertTrue(resume_login.wait(8))

        def hold_round(scope, *args, **kwargs):
            result = record(scope, *args, **kwargs)
            if scope == PRICEAI:
                catalogue_saved.set()
                self.assertTrue(complete_round.wait(8))
            return result

        self.smtp.login.side_effect = hold_login
        with patch.object(self.monitor, "_record", hold_round), ThreadPoolExecutor(max_workers=2) as workers:
            original = workers.submit(self.deliver)
            try:
                self.assertTrue(authenticating.wait(4))
                self.fixture.store_rows[0]["min_order_quantity"] = 2
                self.fixture.store_rows[1]["price"] = 16
                self.fixture.aggregate_rows[1]["price"] = 17
                refresh = workers.submit(self.sample, 5)
                self.assertTrue(catalogue_saved.wait(4))
                round_state, quotes = self.monitor.latest_round()
                self.assertIsNone(round_state["completed_at"])
                totals = {(quote["source"], quote["url"]): quote["total_price"]
                          for quote in quotes if quote["stock"] is True}
                self.assertEqual(totals["店铺", PRODUCTS + "G8101"], "24.00")
                self.assertEqual(totals["店铺", PRODUCTS + "G8701"], "16.00")
                self.assertEqual(totals[PRICEAI, PRODUCTS + "G8705"], "17.00")

                resume_login.set()
                original.result(timeout=4)
                self.smtp.send_message.assert_called_once()
                body = self.check_digest(["G8702", "G8703", "G8704"])
                self.assertIn("¥10.00", body)
                self.assertIn("2026-12-03 11:00", body)
            finally:
                resume_login.set()
                complete_round.set()
            refresh.result(timeout=4)
        self.deliver()
        self.smtp.send_message.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_three_explicit_transient_failures_and_an_ambiguous_submission_are_terminal(self):
        self.configure()
        self.smtp.send_message.side_effect = smtplib.SMTPDataError(451, b"Try later")
        for minute in (0, 5, 10, 15):
            self.sample(minute)
            self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, mail_delivery.MAX_ATTEMPTS)
        self.assertEqual(self.rows()[0]["state"], "failed")
        self.fixture.store_rows[0]["price"] = 11
        self.smtp.send_message.side_effect = smtplib.SMTPServerDisconnected("after sending DATA")
        for minute in (20, 25):
            self.sample(minute)
            self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, mail_delivery.MAX_ATTEMPTS + 1)
        self.assertEqual(self.rows()[1]["state"], "unknown")
        self.assertEqual(self.monitor.email_status()["last_error"], "邮件提交结果不明")

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_background_smtp_releases_database_and_honors_disable_before_data(self):
        self.configure()
        authenticating = Event()
        resume = Event()

        def wait_for_setting(username, password):
            authenticating.set()
            if not resume.wait(4):
                raise AssertionError("Mail worker did not resume")

        self.smtp.login.side_effect = wait_for_setting
        self.fixture.refresh(self.monitor, 0)
        self.addCleanup(resume.set)
        self.assertTrue(authenticating.wait(4))
        self.assertIsNotNone(self.monitor.latest_round()[0]["completed_at"])
        worker = self.monitor._mail_worker
        with closing(sqlite3.connect(self.monitor.db, timeout=.2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
        self.monitor.set_alert_preferences("15", enabled=False)
        resume.set()
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.smtp.send_message.assert_not_called()
        self.assertEqual(self.rows()[0]["state"], "closed")

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_platform_close_during_smtp_login_keeps_other_platform_in_digest(self):
        self.configure()
        linked_shop = "https://wzyp.cn/shop/sample-shop"
        linked = dict(item("G8999", 11), url="https://wzyp.cn/item/sample", shop_url=linked_shop)
        self.monitor.set_shop("链动测试店", linked_shop)
        rows = {SHOP: self.fixture.store_rows, linked_shop: [linked]}

        def catalogue(seed, _fetch):
            return rows[seed["url"]], []

        with (patch("monitor_core.fetch_priceai", return_value=([], [], [])),
              patch("monitor_core.fetch_pricememo", return_value=([], [], [])),
              patch("monitor_core.discover_shop", side_effect=catalogue),
              patch.object(self.monitor, "_schedule_email"),
              patch.object(market_metrics, "deliver_pending")):
            self.monitor.refresh()
        self.assertEqual(len(self.rows()), 2)

        authenticating, resume = Event(), Event()

        def hold_login(_username, _password):
            authenticating.set()
            self.assertTrue(resume.wait(4))

        self.smtp.login.side_effect = hold_login
        with ThreadPoolExecutor(max_workers=1) as worker:
            sending = worker.submit(self.deliver)
            try:
                self.assertTrue(authenticating.wait(4))
                self.monitor.set_platform_16688_enabled(False)
            finally:
                resume.set()
            sending.result(5)

        self.smtp.send_message.assert_called_once()
        message = self.smtp.send_message.call_args.args[0]
        self.assertEqual(message["Subject"], "价格监控到价提醒 · 1 条")
        self.assertIn(linked["url"], message.get_content())
        self.assertNotIn(PRODUCTS + "G8101", message.get_content())
        with self.monitor.connect() as db:
            deliveries = {row["url"]: (row["state"], row["error"]) for row in db.execute("""
                SELECT a.url,e.state,e.error FROM email_delivery e JOIN market_alerts a ON a.id=e.alert_id""")}
        self.assertEqual(deliveries[PRODUCTS + "G8101"], ("closed", "16688 已关闭"))
        self.assertEqual(deliveries[linked["url"]], ("sent", ""))


if __name__ == "__main__":
    unittest.main()
