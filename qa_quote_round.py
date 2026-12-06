"""Offline checks for live quote-table revisions and history."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from monitor_core import BEIJING, PRICEAI, Monitor
from portable_shops import PortableShops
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
        self.monitor.set_platform_16688_enabled(True)

    def new_monitor(self):
        return Monitor(self.folder, clock=lambda: self.now, starter_shops=(("A", FIRST), ("B", SECOND)))

    def finish(self, revision):
        with self.monitor.connect() as db:
            self.monitor._finish_quote_round(db, revision, self.now)

    def test_scan_schedule_upgrades_existing_database_and_persists_user_choice(self):
        revision = self.monitor._begin_quote_round()
        self.monitor._record(FIRST, "A", [offer("G1001")], [], quote_revision=revision)
        self.finish(revision)
        with self.monitor.connect() as db:
            db.execute("DROP TABLE scan_schedule")
        upgraded = self.new_monitor()
        self.assertEqual(upgraded.scan_interval_minutes(), 30)
        self.assertTrue(upgraded.platform_16688_enabled())
        self.assertEqual(len(upgraded.latest_round()[1]), 1)
        for minutes in (1, 1440, " 45 "):
            self.assertEqual(upgraded.set_scan_interval_minutes(minutes), int(minutes))
        self.assertEqual(self.new_monitor().scan_interval_minutes(), 45)
        for invalid in (0, -1, 1441, True, 1.5, "1.5", "", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                upgraded.set_scan_interval_minutes(invalid)
        self.assertEqual(upgraded.scan_interval_minutes(), 45)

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

    def test_conditional_poll_skips_query_and_format_when_quote_data_unchanged(self):
        token, empty = self.monitor.latest_round_if_changed()
        self.assertEqual(empty, (None, []))
        with patch.object(self.monitor, "_read_latest_round", side_effect=AssertionError("read full table")):
            self.assertEqual(self.monitor.latest_round_if_changed(token), (token, None))

        revision = self.monitor._begin_quote_round()
        row = offer("G1001")
        self.monitor._record(FIRST, "A", [row], [], quote_revision=revision)
        token, snapshot = self.monitor.latest_round_if_changed(token)
        self.assertEqual(snapshot, self.monitor.latest_round())
        with patch.object(self.monitor, "_format_quotes", side_effect=AssertionError("format full table")):
            with self.monitor.connect() as db:
                db.execute("UPDATE shops SET last_visit=100 WHERE url=?", (FIRST,))
            self.assertEqual(self.monitor.latest_round_if_changed(token), (token, None))

        self.monitor._record(FIRST, "A", [dict(row, price=11)], [], quote_revision=revision)
        token, (state, changed) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(state["revision"], revision)
        self.assertEqual(changed[0]["price"], "11.00")
        self.finish(revision)
        token, (state, changed) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(state["completed_at"], self.now.timestamp())
        self.assertEqual(changed, self.monitor.latest_round()[1])

    def test_conditional_poll_keeps_version_and_data_in_one_read_snapshot(self):
        revision = self.monitor._begin_quote_round()
        row = offer("G1001")
        self.monitor._record(FIRST, "A", [row], [], quote_revision=revision)
        read = self.monitor._read_latest_round
        url = row["url"]

        def update_during_read(db):
            with self.monitor.connect() as writer:
                writer.execute("UPDATE offers SET price='7.00' WHERE url=?", (url,))
            return read(db)

        with patch.object(self.monitor, "_read_latest_round", side_effect=update_during_read):
            token, (_, snapshot) = self.monitor.latest_round_if_changed()
        self.assertEqual(snapshot[0]["price"], "12.00")
        token, (_, changed) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(changed[0]["price"], "7.00")

        with self.monitor.connect() as db:
            db.execute("UPDATE offers SET price='2.00' WHERE url=?", (url,))
            db.rollback()
        self.assertEqual(self.monitor.latest_round_if_changed(token), (token, None))

    def test_conditional_poll_detects_external_portable_shop_and_local_exclusions(self):
        path = Path(self.folder) / "shops.json"
        path.write_text(json.dumps({"shops": [{"url": FIRST}]}), encoding="utf-8")
        self.monitor = Monitor(self.folder, clock=lambda: self.now, starter_shops=(("A", FIRST),),
                               shop_list=path)
        revision = self.monitor._begin_quote_round()
        row = offer("G1001")
        self.monitor._record(FIRST, "A", [row], [], quote_revision=revision)
        self.finish(revision)
        token, (_, initial) = self.monitor.latest_round_if_changed()
        self.assertEqual(len(initial), 1)

        PortableShops(path).toggle(FIRST, False)
        token, (_, disabled) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(disabled, [])
        PortableShops(path).toggle(FIRST, True)
        token, (_, enabled) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(enabled, initial)

        another = self.new_monitor()
        another.set_offer_blocked(row)
        token, (_, blocked) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(blocked, [])
        another.set_offer_blocked(row, False)
        token, (_, unblocked) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(unblocked, initial)

    def test_conditional_poll_updates_time_based_fields(self):
        revision = self.monitor._begin_quote_round()
        rows = [
            offer("G1001", title="5x Team 二车 2026/12/04 15:01踢"),
            offer("G1002"),
            offer("G1003", title="5x Team 二车 2026/12/04 15:01以前踢"),
        ]
        self.monitor._record(FIRST, "A", rows, [], quote_revision=revision)
        self.finish(revision)
        token, (_, snapshot) = self.monitor.latest_round_if_changed()
        self.assertTrue(all(row["stock"] for row in snapshot))
        self.assertIn("到期待核", next(row["status"] for row in snapshot if row["url"].endswith("G1003")))
        self.now += timedelta(seconds=30)
        self.assertEqual(self.monitor.latest_round_if_changed(token), (token, None))

        self.now += timedelta(seconds=30)
        token, (_, expired) = self.monitor.latest_round_if_changed(token)
        self.assertIsNone(expired[0]["stock"])
        self.assertIn("已到期", expired[0]["status"])
        self.assertIn("已到期", next(row["status"] for row in expired if row["url"].endswith("G1003")))
        self.now = START + timedelta(minutes=15)
        token, (_, not_stale_yet) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(not_stale_yet, expired)
        self.now += timedelta(seconds=1)
        token, (_, stale) = self.monitor.latest_round_if_changed(token)
        relative = next(row for row in stale if row["url"].endswith("G1002"))
        self.assertIn("上次记录", relative["status"])
        self.assertIsNone(relative["stock"])

        self.now = START
        _, (_, fresh_again) = self.monitor.latest_round_if_changed(token)
        self.assertEqual(fresh_again, snapshot)

    def test_conditional_poll_reinterprets_partial_dates_across_midnight(self):
        self.now = START.replace(hour=23, minute=59)
        revision = self.monitor._begin_quote_round()
        row = offer("G1001", title="5x Team 二车 今天24点踢", listed_at=START.isoformat())
        self.monitor._record(FIRST, "A", [row], [], quote_revision=revision)
        self.finish(revision)
        token, (_, [before]) = self.monitor.latest_round_if_changed()
        self.assertTrue(before["stock"])
        self.now += timedelta(minutes=1)
        _, (_, [after]) = self.monitor.latest_round_if_changed(token)
        self.assertIsNone(after["stock"])
        self.assertIn("已到期", after["status"])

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

    def test_saved_history_uses_old_samples_after_restart_and_pages_past_ties(self):
        original = self.monitor._begin_quote_round()
        head = offer("G1001", price=7, title="5x Team 头车 上车后 5 小时踢 A_1", min_order_quantity=2)
        second = offer("G1002", stock=False, title="5x Team 二车 上车后 5 小时踢 AA1")
        self.monitor._record(FIRST, "A", [head, second], [], quote_revision=original)
        self.finish(original)

        self.now += timedelta(hours=11)
        current = self.monitor._begin_quote_round()
        latest = offer("G1003")
        self.monitor._record(SECOND, "B", [latest], [], quote_revision=current)
        self.finish(current)

        resumed = self.new_monitor()
        self.assertEqual([row["url"] for row in resumed.latest_round()[1]], [latest["url"]])
        relevant = resumed.saved_history(tier=1, stock="in", source="店铺", search="a_1")
        self.assertEqual(len(relevant), 1)
        self.assertEqual((relevant[0]["url"], relevant[0]["total_price"], relevant[0]["hourly_price"]),
                         (head["url"], "14.00", "2.80"))
        self.assertEqual([row["url"] for row in resumed.saved_history(stock="out")], [second["url"]])
        self.assertEqual([row["url"] for row in resumed.saved_history(hours=10)], [latest["url"]])

        page_urls = []
        before = None
        for _ in range(3):
            row, = resumed.saved_history(before=before, limit=1)
            before = (row["checked_at"], row["offer_id"])
            page_urls.append(row["url"])
        self.assertEqual(page_urls, [latest["url"], second["url"], head["url"]])
        self.assertEqual(resumed.saved_history(before=before, limit=1), [])

    def test_upgrade_hides_misclassified_plus_without_reusing_its_history(self):
        revision = self.monitor._begin_quote_round()
        ancillary = offer("G4100", title="【美国专线】OpenAI Plus/Codex 接马｜美国号码短信验证码｜页面手动取号")
        team_ancillary = offer("G4101", title="5x Team 二车｜只卖短信验证码")
        category_only = offer("G4200", title="笔记本套餐 会员成品号", context="chatgpt-plus")
        team = offer("G4300")
        # Emulate quotes saved before the auxiliary-service exclusions.
        with patch("monitor_core.tier_for", side_effect=[4, 2, 4, 2]):
            self.monitor._record(FIRST, "A", [ancillary, team_ancillary, category_only, team], [],
                                 quote_revision=revision)
        self.finish(revision)
        with self.monitor.connect() as db:
            hidden_id = db.execute("SELECT id FROM offers WHERE url=?", (ancillary["url"],)).fetchone()[0]
            before = [tuple(row) for row in db.execute("SELECT * FROM samples ORDER BY offer_id")]
            db.execute("PRAGMA user_version=1")

        resumed = self.new_monitor()
        self.assertCountEqual([row["url"] for row in resumed.latest()], [category_only["url"], team["url"]])
        self.assertCountEqual([row["url"] for row in resumed.latest_round()[1]], [category_only["url"], team["url"]])
        self.assertCountEqual([row["url"] for row in resumed.saved_history()], [category_only["url"], team["url"]])
        self.assertEqual([row["url"] for row in resumed.saved_history(tier=4)], [category_only["url"]])
        with resumed.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM samples ORDER BY offer_id")], before)
            self.assertEqual(tuple(db.execute("SELECT tier,seen FROM offers WHERE id=?", (hidden_id,)).fetchone()),
                             (None, 0))

        self.now += timedelta(minutes=5)
        revision = resumed._begin_quote_round()
        legitimate = offer("G4100", title="ChatGPT Plus 正价代充 30天", price=99)
        resumed._record(FIRST, "A", [ancillary], [], quote_revision=revision)
        resumed._record(FIRST, "A", [legitimate], [], quote_revision=revision,
                        sampled_at=self.now + timedelta(microseconds=1))
        self.finish(revision)
        with patch("product_filter.automatic_exclusion", side_effect=AssertionError("migration already applied")):
            _, [listed] = self.new_monitor().latest_round()
        self.assertEqual((listed["title"], listed["tier"]), (legitimate["title"], 4))
        self.assertNotEqual(listed["id"], hidden_id)
        self.assertEqual([sample["price"] for sample in resumed.history(listed)], ["99.00"])
        self.assertFalse(resumed.history({"id": hidden_id}))
        with resumed.connect() as db:
            self.assertEqual(db.execute("SELECT price FROM samples WHERE offer_id=?", (hidden_id,)).fetchone()[0],
                             "12.00")

    def test_upgrade_backfills_canonical_keys_and_blocking_does_not_cut_history_pages_short(self):
        revision = self.monitor._begin_quote_round()
        rows = [
            offer("G4601", variant="monthly"),
            offer("G4601", variant="yearly"),
            offer("G4602"),
            offer("G4603"),
        ]
        self.monitor._record(FIRST, "A", rows, [], quote_revision=revision)
        self.finish(revision)
        with self.monitor.connect() as db:
            db.execute("ALTER TABLE offers DROP COLUMN normalized_product")
        resumed = self.new_monitor()
        blocked_url = "https://16688.store/goods/g4601?utm_source=priceai"
        resumed.set_offer_blocked({"url": blocked_url, "variant": "monthly"})
        # Put a blocked record ahead of a visible record at the same timestamp.
        with resumed.connect() as db:
            db.execute("UPDATE samples SET checked_at='2026-12-04 15:00:01' WHERE offer_id=("
                       "SELECT id FROM offers WHERE url=? AND variant='monthly')", (rows[0]["url"],))
        page = resumed.saved_history(limit=2)
        self.assertEqual(len(page), 2)
        cursor = (page[-1]["checked_at"], page[-1]["offer_id"])
        second_page = resumed.saved_history(before=cursor, limit=2)
        self.assertCountEqual([(row["url"], row["variant"]) for row in page + second_page],
                              [(rows[1]["url"], "yearly"), (rows[2]["url"], ""), (rows[3]["url"], "")])
        resumed.set_offer_blocked(resumed.blocked_offers()[0], False)
        self.assertEqual(resumed.saved_history(limit=1)[0]["variant"], "monthly")

    def test_duration_filter_uses_usable_time_only(self):
        revision = self.monitor._begin_quote_round()
        rows = [
            offer("G3100", title="5x Team 二车 上车后10小时踢"),
            offer("G3101", title="5x Team 二车 12/4 23点踢"),
            offer("G3102", title="5x Team 二车 质保10小时"),
            offer("G3103", title="5x Team 二车 12/4 12点踢"),
        ]
        self.monitor._record(FIRST, "A", rows, [], quote_revision=revision)
        current = {row["url"]: row["remaining_hours"] for row in self.monitor.latest_round()[1]}
        self.assertEqual([current[row["url"]] for row in rows], [10, 8, None, None])
        for shift, inside in ((-1, False), (0, True), (1, True)):
            self.now = START - timedelta(hours=2) + timedelta(seconds=shift)
            quote = next(row for row in self.monitor.latest_round()[1] if row["url"] == rows[1]["url"])
            self.assertEqual(quote["remaining_hours"] <= 10, inside)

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
