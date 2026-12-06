"""Regression checks for legacy and in-flight verification-service alerts."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import market_metrics
from qa_features import Fixture, PRODUCTS, SHOP, item


VERIFICATION = "【美国专线】OpenAI Plus/Codex 接马｜美国号码短信验证码｜页面手动取号"


class ExcludedAlertTests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.fixture = Fixture(Path(scratch))
        self.monitor = self.fixture.build()
        self.fixture.store_rows = [item("G8811", 8, title="ChatGPT Plus 会员月卡"), item("G8812", 12)]
        with patch.object(market_metrics, "deliver_pending"):
            self.fixture.refresh(self.monitor, 0)
        self.excluded_url = PRODUCTS + "G8811"
        self.eligible_url = PRODUCTS + "G8812"

    def _deliver(self):
        return market_metrics.deliver_pending(self.monitor.connect, self.fixture.notified, self.monitor.clock)

    def test_latest_store_title_is_checked_after_windows_claim(self):
        alert = self.monitor.alerts(4)[0]
        claimed = market_metrics._claim_pending(self.monitor.connect, self.fixture.moment.timestamp())
        self.assertEqual(claimed, alert["id"])
        # Model a new offer observation after the alert was queued and claimed,
        # before the next round updates the latest completed market revision.
        with self.monitor.connect() as db:
            db.execute("UPDATE offers SET title=? WHERE url=?", (VERIFICATION, self.excluded_url))
        self.assertFalse(market_metrics._submit_claim(self.monitor.connect, claimed, self.fixture.notified,
                                                     self.monitor.clock))
        self.assertEqual(self.fixture.notifications, [])
        self.assertEqual(self._deliver(), 1)
        self.assertEqual([event["url"] for event in self.fixture.notifications], [self.eligible_url])
        self.assertEqual(self._deliver(), 0)

    def test_original_service_evidence_cancels_queued_alert_without_rewriting_history(self):
        alert = self.monitor.alerts(4)[0]
        claimed = market_metrics._claim_pending(self.monitor.connect, self.fixture.moment.timestamp())
        self.assertEqual(claimed, alert["id"])
        store_offer = next(row for row in self.monitor.latest() if row["url"] == self.excluded_url)
        self.fixture.moment += timedelta(minutes=1)
        revision = self.monitor._begin_quote_round()
        service = item("G8811", 2, title=VERIFICATION)
        self.monitor._record(SHOP, "测试店铺", [service], [], quote_revision=revision)
        self.assertFalse(market_metrics._submit_claim(self.monitor.connect, claimed, self.fixture.notified,
                                                     self.monitor.clock))
        self.assertIn("验证码", self.monitor.alerts(4)[0]["delivery"])
        self.assertNotIn(self.excluded_url, [row["url"] for row in self.monitor.latest()])
        self.assertEqual([sample["price"] for sample in self.monitor.history(store_offer)], ["8.00"])
        self.assertEqual(self._deliver(), 1)
        self.assertEqual([event["url"] for event in self.fixture.notifications], [self.eligible_url])

    def test_upgrade_cancels_legacy_pending_alert_without_offer_ids(self):
        with self.monitor.connect() as db:
            db.execute("UPDATE market_alerts SET title=? WHERE url=?", (VERIFICATION, self.excluded_url))
            db.execute("ALTER TABLE market_alerts DROP COLUMN inventory_offer_id")
            db.execute("ALTER TABLE market_alerts DROP COLUMN price_offer_id")
        self.monitor = self.fixture.build()
        self.assertEqual(self._deliver(), 1)
        self.assertEqual([event["url"] for event in self.fixture.notifications], [self.eligible_url])
        self.assertEqual(self.monitor.alerts(4)[0]["title"], VERIFICATION)

    def test_platform_close_cancels_queued_windows_alert_and_reopen_deduplicates(self):
        now = self.fixture.moment.timestamp()
        delivered = market_metrics._claim_pending(self.monitor.connect, now)
        self.assertTrue(market_metrics._submit_claim(self.monitor.connect, delivered, self.fixture.notified,
                                                    self.monitor.clock))
        pending = market_metrics._claim_pending(self.monitor.connect, now)
        self.monitor.set_platform_16688_enabled(False)
        self.assertFalse(market_metrics._submit_claim(self.monitor.connect, pending, self.fixture.notified,
                                                     self.monitor.clock))
        with self.monitor.connect() as db:
            states = {row["id"]: (row["state"], row["delivery"]) for row in db.execute(
                "SELECT id,state,delivery FROM market_alerts")}
        self.assertEqual(states[delivered], ("complete", "已提交 Windows"))
        self.assertEqual(states[pending], ("closed", "16688 已关闭"))

        self.monitor = self.fixture.build()
        self.fixture.refresh(self.monitor, 5)
        self.assertEqual(len(self.fixture.notifications), 1)
        self.fixture.store_rows[0]["price"] = 7
        self.fixture.refresh(self.monitor, 10)
        self.assertEqual(self.fixture.notifications[-1]["price"], "7.00")
        self.assertEqual(len(self.fixture.notifications), 2)


if __name__ == "__main__":
    unittest.main()
