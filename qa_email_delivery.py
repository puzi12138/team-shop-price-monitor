"""Exercise email preferences and the outbox without submitting real mail."""

from contextlib import closing
from pathlib import Path
import smtplib
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import mail_delivery
from qa_features import Fixture, item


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
        self.assertIn("G8101", self.smtp.send_message.call_args.args[0].get_content())
        self.monitor = self.fixture.build()
        self.sample(10)
        self.deliver()
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(self.smtp.send_message.call_count, 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows user DPAPI")
    def test_email_failure_retries_only_fresh_same_quote_after_windows_accepts(self):
        self.configure()
        self.smtp.send_message.side_effect = [smtplib.SMTPDataError(451, b"untrusted text"), {}]
        self.sample(0)
        self.deliver()
        self.assertEqual(self.monitor.alerts()[0]["delivery"], "已提交 Windows")
        self.assertEqual(self.monitor.alerts()[0]["email_delivery"], "邮件待核实")
        self.assertEqual(self.monitor.email_status()["last_error"], "SMTP 暂未接收邮件")
        self.assertNotIn("untrusted text", self.monitor.alerts()[0]["email_error"])
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.fixture.store_rows[0]["stock"] = None
        self.sample(5)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.fixture.store_rows[0]["stock"] = True
        self.monitor = self.fixture.build()
        self.sample(10)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 2)
        self.assertEqual(len(self.fixture.notifications), 1)
        self.assertEqual(self.rows()[0]["attempts"], 2)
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
        subjects = [call.args[0]["Subject"] for call in self.smtp.send_message.call_args_list]
        self.assertCountEqual(subjects, ["头车到价提醒 · ¥12.00", "Plus到价提醒 · ¥30.00"])
        self.assertEqual(self.monitor.alerts(2)[0]["email_delivery"], "邮件已取消")
        self.assertEqual(self.monitor.alerts(3)[0]["email_delivery"], "邮件已取消")

        self.monitor.set_alert_preferences_by_tier({2: {"threshold": "13", "inclusive": True, "enabled": True}})
        self.sample(5)
        self.deliver()
        self.assertEqual(self.smtp.send_message.call_count, 3)
        self.assertEqual(self.smtp.send_message.call_args.args[0]["Subject"], "二车到价提醒 · ¥13.00")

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


if __name__ == "__main__":
    unittest.main()
