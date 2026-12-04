"""Offline checks for live quote-table revisions and history."""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_core import BEIJING, PRICEAI, Monitor
from price_source import fetch_priceai


BASE = "https://www.16688.com.cn"
FIRST = f"{BASE}/shop/S111"
SECOND = f"{BASE}/shop/S222"
START = datetime(2026, 12, 4, 15, tzinfo=BEIJING)


def offer(number, stock=True, **overrides):
    row = dict(title="5x Team 二车 上车后 5 小时踢", url=f"{BASE}/goods/{number}", price=12, stock=stock)
    row.update(overrides)
    return row


class QuoteRoundTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.now = START
        self.monitor = self.new_monitor()

    def new_monitor(self):
        return Monitor(self.folder, clock=lambda: self.now, starter_shops=(("A", FIRST), ("B", SECOND)))

    def finish(self, revision):
        with self.monitor.connect() as db:
            self.monitor._finish_quote_round(db, revision, self.now)

    def test_only_this_round_with_real_sample_time_and_history(self):
        self.assertEqual(self.monitor.latest_round(), (None, []))
        revision = self.monitor._begin_quote_round()
        self.monitor._record(FIRST, "A", [offer("G1001")], [], quote_revision=revision)
        self.monitor._record(SECOND, "B", [offer("G1002", False)], [], quote_revision=revision)
        state, rows = self.monitor.latest_round()
        self.assertIsNone(state["completed_at"])
        self.assertEqual([(row["stock"], row["shop"]) for row in rows], [(True, "A"), (False, "B")])
        self.assertIn("结束后", rows[0]["trend_reason"])
        self.assertIsNone(rows[0]["trend_total"])
        self.assertIsNone(rows[0]["trend_hourly"])
        first = rows[0]
        self.finish(revision)
        self.assertEqual(self.monitor.latest_round()[0]["completed_at"], START.timestamp())

        self.now += timedelta(minutes=5)
        revision = self.monitor._begin_quote_round()
        self.assertEqual(self.monitor.latest_round()[1], [])
        self.monitor._record(FIRST, "A", [], ["读取失败"], failed=True, quote_revision=revision)
        self.monitor._record(SECOND, "B", [offer("G1002")], [], quote_revision=revision,
                             sampled_at=self.now + timedelta(seconds=2))
        state, rows = self.monitor.latest_round()
        self.assertEqual(state["started_at"], self.now.timestamp())
        self.assertEqual([(row["shop"], row["checked_at"]) for row in rows], [("B", "2026-12-04 15:05:02")])
        self.now += timedelta(seconds=3)
        self.finish(revision)
        self.assertEqual(len(self.monitor.history(first)), 1)
        self.assertEqual(len(self.monitor.history(rows[0])), 2)
        self.assertEqual(len(self.monitor.latest()), 2)

    def test_stale_and_replayed_aggregate_rows_do_not_enter_round_table(self):
        first_revision = self.monitor._begin_quote_round()
        current = offer("G1001", source_time=self.now.isoformat())
        self.monitor._record(PRICEAI, PRICEAI, [current], [], quote_revision=first_revision)
        self.assertEqual(len(self.monitor.latest_round()[1]), 1)
        self.finish(first_revision)

        self.now += timedelta(minutes=5)
        revision = self.monitor._begin_quote_round()
        new = offer("G2001", source_time=self.now.isoformat())
        stale = offer("G2002", source_stale=True)
        replay = offer("G2003", snapshot_reused=True)
        self.monitor._record(PRICEAI, PRICEAI, [current, new, stale, replay], [], quote_revision=revision)
        self.assertEqual([row["url"] for row in self.monitor.latest_round()[1]], [new["url"]])

    def test_unchanged_local_snapshot_is_marked_as_reused(self):
        path = Path(self.folder) / "price-cache.json"
        fetch = Mock()
        with patch("price_source._update_snapshot") as update, patch("price_source._parse_snapshot") as parse:
            parse.side_effect = lambda *_: ([offer("G1001")], [], [])
            initial, _, _ = fetch_priceai(fetch, cache_path=path)
            later, _, _ = fetch_priceai(fetch, cache_path=path)
        update.assert_called_once()
        self.assertNotIn("snapshot_reused", initial[0])
        self.assertTrue(later[0]["snapshot_reused"])

    def test_abandoned_partial_rows_are_removed_but_completed_round_survives_restart(self):
        first_revision = self.monitor._begin_quote_round()
        self.monitor._record(FIRST, "A", [offer("G1001")], [], quote_revision=first_revision)
        recovered = self.new_monitor()
        self.assertEqual(recovered.latest_round(), (None, []))
        self.assertEqual(len(recovered.latest()), 1)

        new_revision = recovered._begin_quote_round()
        self.assertGreater(new_revision, first_revision)
        recovered._record(SECOND, "B", [offer("G1002")], [], quote_revision=new_revision)
        with recovered.connect() as db:
            recovered._finish_quote_round(db, new_revision, self.now)
        recovered._abort_quote_round(new_revision)
        self.assertEqual([r["shop"] for r in self.new_monitor().latest_round()[1]], ["B"])

    def test_second_instance_preserves_current_scan_when_lock_is_held(self):
        import msvcrt

        with (Path(self.folder) / "refresh.lock").open("a+b") as lockfile:
            lockfile.seek(0)
            msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            revision = self.monitor._begin_quote_round()
            self.monitor._record(FIRST, "A", [offer("G1001")], [], quote_revision=revision)
            reader = self.new_monitor()
            state, rows = reader.latest_round()
            self.assertEqual(state["revision"], revision)
            self.assertEqual([r["shop"] for r in rows], ["A"])

    def test_current_shop_disable_and_late_previous_generation(self):
        previous = self.monitor._begin_quote_round()
        revision = self.monitor._begin_quote_round()
        self.monitor._record(SECOND, "B", [offer("G1002")], [], quote_revision=revision)
        self.monitor._record(SECOND, "B", [offer("G1002", price=10)], [], quote_revision=previous)
        old = self.monitor.latest_round()[1][0]
        self.assertEqual(old["shop"], "B")
        self.assertEqual(old["price"], "12.00")
        self.monitor.toggle_shop(SECOND, False)
        self.assertEqual(self.monitor.latest_round()[1], [])
        self.monitor.toggle_shop(SECOND, True)
        self.assertEqual(self.monitor.latest_round()[1], [])
        self.assertEqual(len(self.monitor.history(old)), 1)

    def test_refresh_failure_abandons_partially_updated_table(self):
        def read_then_fail(_report, _observed, revision):
            self.monitor._record(FIRST, "A", [offer("G1001")], [], quote_revision=revision)
            self.assertEqual(len(self.monitor.latest_round()[1]), 1)
            raise RuntimeError("scan interrupted")

        with patch.object(self.monitor, "_collect_catalogues", side_effect=read_then_fail):
            with self.assertRaisesRegex(RuntimeError, "scan interrupted"):
                self.monitor.refresh()
        self.assertEqual(self.monitor.latest_round(), (None, []))
        self.assertEqual(len(self.monitor.latest()), 1)
