"""Offline acceptance checks for totals, hourly prices, and notification history."""

import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import monitor_core
from market_metrics import LEGACY_BUCKET_SECONDS, REFRESH_SECONDS


SHOP = "https://www.16688.com.cn/shop/S101"
PRODUCTS = "https://www.16688.com.cn/goods/"
EPOCH = datetime(2026, 12, 3, 11, tzinfo=monitor_core.BEIJING)


def item(key, price, *, tier=2, title=None, stock=True, variant="", quantity=1, currency="CNY"):
    return {
        "title": title or f"5x Team 第{tier}轮 {key}",
        "url": PRODUCTS + key,
        "stock": stock,
        "price": price,
        "currency": currency,
        "variant": variant,
        "min_order_quantity": quantity,
        "shop": "测试店铺",
        "shop_url": SHOP,
    }


class Fixture:
    def __init__(self, path):
        self.path = path
        self.moment = EPOCH
        self.store_rows = []
        self.aggregate_rows = []
        self.notifications = []
        self.details = {}
        self.detail_checks = []
        self.delivery_results = []

    def build(self):
        monitor = monitor_core.Monitor(
            self.path,
            fetch=self.offline_fetch,
            starter_shops=(("测试店铺", SHOP),),
            notifier=self.notified,
            clock=lambda: self.moment,
        )
        monitor.set_platform_16688_enabled(True)
        return monitor

    def offline_fetch(self, url, payload=None):
        if url.endswith("/shopApi/goods/detail") and isinstance(payload, dict):
            code = payload["goods_no"]
            self.detail_checks.append(code)
            if code in self.details:
                data = {"code": 1, "data": self.details[code]}
                return url, "application/json", json.dumps(data).encode("utf-8")
        raise OSError("测试环境不访问网络")

    def notified(self, event):
        self.notifications.append(dict(event))
        return self.delivery_results.pop(0) if self.delivery_results else (True, "已提交 Windows")

    def refresh(self, monitor, minutes):
        self.moment = EPOCH + timedelta(minutes=minutes)
        input_time = self.moment.isoformat()
        direct_rows = [dict(row) for row in self.store_rows]
        aggregate_rows = [dict(row, source_time=input_time) for row in self.aggregate_rows]
        with patch.object(monitor_core, "fetch_priceai", return_value=(aggregate_rows, [], [])), patch.object(
            monitor_core, "fetch_pricememo", return_value=([], [], [])), patch.object(
            monitor_core, "discover_shop", return_value=(direct_rows, [])
        ):
            monitor.refresh()

    def latest(self, monitor, key, source="店铺", *, tier=None, variant=None):
        matching = [
            row for row in monitor.latest() if row["url"] == PRODUCTS + key and row["source"] == source
            and (tier is None or row["tier"] == tier)
            and (variant is None or row["variant"] == variant)
        ]
        if len(matching) != 1:
            raise AssertionError(f"Expected one row for {key}/{source}, found {len(matching)}")
        return matching[0]


class MonitorFeatureAcceptance(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name)
        self.fixture = Fixture(self.path)

    def check_points(self, monitor, tier, metric, expected):
        actual = {
            point["bucket"]: (Decimal(str(point["value"])), point["url"])
            for point in monitor.trend(tier, metric)
            if point.get("value") not in (None, "")
        }
        converted = {
            int((EPOCH + timedelta(minutes=minute)).timestamp()): (Decimal(str(value)), PRODUCTS + key)
            for minute, value, key in expected
        }
        self.assertEqual(actual, converted)

    def check_participation(self, row, total, hourly):
        self.assertIs(row["trend_total"], total, row["title"])
        self.assertIs(row["trend_hourly"], hourly, row["title"])
        self.assertTrue(row["trend_reason"], row["title"])
        self.assertTrue(row["trend_hourly_reason"], row["title"])

    def test_trend_and_alert_eligibility(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [
            item("G1001", 12, title="5x Team 二车 2026/12/03 13:00踢"),
            item("G1002", 20, title="5x Team 二车 上车后5小时踢"),
            item("G1003", 15, tier=3),
            item("G1004", 8, tier=3, quantity=2),
            item("G1005", 3, title="5x Team 三车 23点踢"),
            item("G1006", 2, title="5x Team 二车 2026-12-03 10:00踢"),
            item("G1007", 1, stock=False),
            item("G1008", 1, tier=3, stock=None),
            item("G1009", 1, tier=3, currency="USD"),
        ]
        self.fixture.aggregate_rows = [
            item("G1001", 2, title="5x Team 二车 2026/12/03 13:00踢"),
            item("G1007", 1),
            item("G1010", 1, tier=3),
            dict(item("G1011", 1, tier=3), source_stale=True),
        ]
        self.fixture.refresh(monitor, 0)
        self.check_points(monitor, 2, "total", [(0, 12, "G1001")])
        self.check_points(monitor, 2, "hourly", [(0, 4, "G1002")])
        self.check_points(monitor, 3, "total", [(0, 3, "G1005")])
        self.check_points(monitor, 3, "hourly", [])
        total_third_car = monitor.trend(3, "total")[0]
        self.assertEqual(total_third_car["qualifier"], "到期待核")
        self.assertEqual(total_third_car["source"], "店铺")
        self.assertEqual([(row["url"], row["tier"]) for row in monitor.alerts()], [(PRODUCTS + "G1001", 2)])
        self.assertEqual(len(self.fixture.notifications), 1)
        self.assertEqual(monitor.alerts()[0]["delivery"], "已提交 Windows")
        self.assertEqual(Decimal(str(monitor.alerts()[0]["price"])), Decimal("12"))
        self.assertEqual(monitor.alerts(3), [])

        get = self.fixture.latest
        for product, total, hourly in [
            ("G1001", True, True),     # Not the cheapest per hour.
            ("G1002", True, True),     # Not the cheapest to buy.
            ("G1003", True, False),    # No known usage time.
            ("G1004", True, False),    # Not the cheapest after the minimum quantity.
            ("G1005", True, False),    # Valid purchase price with unresolved deadline.
            ("G1006", False, False),   # Explicitly expired.
            ("G1007", False, False),   # Known out of stock.
            ("G1008", False, False),   # Current stock was not established.
            ("G1009", False, False),   # Not a CNY price.
        ]:
            with self.subTest(product=product):
                self.check_participation(get(monitor, product), total, hourly)
        for product in ("G1001", "G1007", "G1010", "G1011"):
            with self.subTest(source="PriceAI", product=product):
                self.check_participation(get(monitor, product, "PriceAI"), False, False)
        unresolved = get(monitor, "G1005")
        self.assertIn("到期待核", unresolved["trend_reason"])
        self.assertIs(unresolved["stock"], True)
        self.assertIn("缺货", get(monitor, "G1007")["trend_reason"])
        self.assertEqual(Decimal(str(get(monitor, "G1001")["hourly_price"])), Decimal("6"))

        self.fixture.store_rows = [row for row in self.fixture.store_rows if row["url"] != PRODUCTS + "G1005"]
        self.fixture.refresh(monitor, 5)
        self.check_points(monitor, 3, "total", [(0, 3, "G1005"), (5, 15, "G1003")])
        last_seen = get(monitor, "G1005")
        self.check_participation(last_seen, False, False)
        self.assertIs(last_seen["stock"], None)
        self.assertEqual(monitor.trend(3, "total")[0]["qualifier"], "到期待核")
        self.assertEqual(len(self.fixture.notifications), 1)

    def test_head_car_is_included_in_trend_and_alerts(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [item("HEAD1", 11.5, tier=1,
                                         title="5x Team 头车 上车后5小时踢")]
        self.fixture.refresh(monitor, 0)
        self.check_points(monitor, 1, "total", [(0, "11.50", "HEAD1")])
        self.check_points(monitor, 1, "hourly", [(0, "2.30", "HEAD1")])
        self.assertEqual([(row["tier"], row["url"]) for row in monitor.alerts(1)],
                         [(1, PRODUCTS + "HEAD1")])
        self.assertEqual(self.fixture.notifications[0]["tier"], 1)

    def test_equal_price_with_resolved_deadline_replaces_pending_bucket_minimum(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [item("G1020", 12, title="5x Team 二车 13:00踢")]
        self.fixture.refresh(monitor, 0)
        self.check_points(monitor, 2, "total", [(0, 12, "G1020")])
        self.assertEqual(monitor.trend(2, "total")[0]["qualifier"], "到期待核")
        self.check_points(monitor, 2, "hourly", [])
        self.assertEqual(monitor.alerts(), [])

        self.fixture.store_rows[0]["title"] = "5x Team 二车 2026/12/03 13:00踢"
        self.fixture.refresh(monitor, 1)
        self.check_points(monitor, 2, "total", [(0, 12, "G1020")])
        point = monitor.trend(2, "total")[0]
        self.assertEqual(point["qualifier"], "")
        self.assertEqual(point["checked_at"], "2026-12-03 11:01:00")
        self.check_points(monitor, 2, "hourly", [(0, "6.05", "G1020")])
        self.assertEqual(len(monitor.alerts()), 1)

    def test_price_alerts_respect_two_prices_and_persist(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [
            item("G2001", 14, variant="a"),
            item("G2001", 14, variant="b"),
            item("G2001", 14, tier=3, variant="a"),
            item("G2002", 16),
            item("G2003", 13),
        ]
        self.fixture.aggregate_rows = [
            item("G2001", 14, variant="a"),
            item("G2002", 11),
            item("G2003", 17),
        ]
        self.fixture.refresh(monitor, 0)
        alerts = monitor.alerts()
        self.assertCountEqual(
            [(row["url"], row["tier"]) for row in alerts],
            [(PRODUCTS + "G2001", 2), (PRODUCTS + "G2001", 2),
             (PRODUCTS + "G2001", 3), (PRODUCTS + "G2003", 2)],
        )
        self.assertEqual(len(self.fixture.notifications), 4)

        monitor = self.fixture.build()
        self.fixture.refresh(monitor, 2)
        self.assertEqual(len(monitor.alerts()), 4)
        self.assertEqual(len(self.fixture.notifications), 4)

        stable = self.fixture.store_rows[1:]
        for minute, price, stock, expected in [
            (4, 14, None, 4),
            (6, 14, True, 4),
            (8, 14, False, 4),
            (10, 14, True, 5),
            (12, 13, True, 6),
            (14, 13, True, 6),
        ]:
            with self.subTest(minute=minute, price=price, stock=stock):
                self.fixture.store_rows = [item("G2001", price, stock=stock, variant="a"), *stable]
                self.fixture.refresh(monitor, minute)
                self.assertEqual(len(monitor.alerts()), expected)
                self.assertEqual(len(self.fixture.notifications), expected)
        self.assertEqual(len(monitor.alerts(2)), 5)
        self.assertEqual(len(monitor.alerts(3)), 1)
        self.assertEqual(Decimal(str(monitor.alerts(2)[0]["price"])), Decimal("13"))

    def test_hourly_history_is_frozen_and_empty_bucket_is_missing(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [item("G3001", 12, title="5x Team 二车 2026-12-03 13:00踢")]
        self.fixture.refresh(monitor, 0)
        first = self.fixture.latest(monitor, "G3001")
        self.assertEqual(Decimal(str(monitor.history(first)[0]["hourly_price"])), Decimal("6"))

        self.fixture.store_rows = []
        self.fixture.refresh(monitor, 5)
        self.fixture.store_rows = [item("G3001", 12, title="5x Team 二车 2026-12-03 13:00踢")]
        self.fixture.refresh(monitor, 10)
        self.check_points(monitor, 2, "total", [(0, 12, "G3001"), (10, 12, "G3001")])
        self.check_points(monitor, 2, "hourly", [(0, 6, "G3001"), (10, "6.55", "G3001")])

        self.fixture.refresh(monitor, 60)
        latest = self.fixture.latest(monitor, "G3001")
        self.assertEqual(Decimal(str(latest["hourly_price"])), Decimal("12"))
        history = monitor.history(latest)
        self.assertEqual([Decimal(str(row["hourly_price"])) for row in history],
                         [Decimal("12"), Decimal("6.55"), Decimal("6")])
        self.assertEqual(len(self.fixture.notifications), 1)

    def test_original_detail_verification_and_alternate_product_link(self):
        monitor = self.fixture.build()
        self.fixture.store_rows = [item("G5004", 12)]
        self.fixture.aggregate_rows = [
            item("G5001", 9, tier=3),
            item("G5002", 8, tier=3),
            item("G5003", 1, tier=3),
            dict(item("G5004", 14), url="https://16688.store/goods/g5004/?utm_source=PriceAI"),
        ]
        self.fixture.details = {
            key: {"goods_no": key, "shop_no": "S101", "name": title, "price": price,
                  "stock_available_quantity": stock, "limit_quantity": 1}
            for key, title, price, stock in [
                ("G5001", "5x Team 第3轮 G5001", 11, 2),
                ("G5002", "5x Team 第3轮 G5002 新标题", 8, 2),
                ("G5003", "5x Team 第3轮 G5003", 1, 0),
            ]
        }
        self.fixture.refresh(monitor, 0)
        self.check_points(monitor, 2, "total", [(0, 12, "G5004")])
        self.check_points(monitor, 3, "total", [(0, 11, "G5001")])
        self.assertCountEqual(self.fixture.detail_checks, ["G5001", "G5002", "G5003"])
        self.assertCountEqual([(row["tier"], Decimal(str(row["price"]))) for row in monitor.alerts()],
                              [(2, Decimal("12")), (3, Decimal("11"))])

    def test_notification_failure_retries_only_after_a_fresh_in_stock_check(self):
        monitor = self.fixture.build()
        self.fixture.delivery_results = [(False, "模拟 Windows 未接受")]
        self.fixture.store_rows = [item("G6001", 10, title="二车 2026-12-03 11:08踢")]
        self.fixture.refresh(monitor, 0)
        self.assertEqual(len(self.fixture.notifications), 1)
        self.assertEqual(self.fixture.notifications[0]["expires_at"], "2026-12-03T11:08:00+08:00")
        self.assertIn("等待再次核实", monitor.alerts()[0]["delivery"])

        self.fixture.store_rows[0]["stock"] = None
        self.fixture.refresh(monitor, 2)
        self.assertEqual(len(self.fixture.notifications), 1)

        self.fixture.store_rows[0]["stock"] = True
        self.fixture.refresh(monitor, 4)
        self.assertEqual(len(monitor.alerts()), 1)
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertEqual(self.fixture.notifications[0]["id"], self.fixture.notifications[1]["id"])
        self.assertEqual(monitor.alerts()[0]["delivery"], "已提交 Windows")

    def test_custom_alert_threshold_notifies_only_newly_eligible_prices_after_restart(self):
        monitor = self.fixture.build()
        self.assertEqual(monitor.alert_preferences(), {"threshold": "15.00", "inclusive": False, "enabled": True})
        self.fixture.store_rows = [item("G6101", 14, tier=1), item("G6102", 18, tier=2),
                                    item("G6103", 9, tier=3, quantity=2), item("G6104", 18.01, tier=3)]
        self.fixture.refresh(monitor, 0)
        self.assertEqual([row["url"] for row in self.fixture.notifications], [PRODUCTS + "G6101"])

        preferences = monitor.set_alert_preferences("18", inclusive=True)
        self.assertEqual(preferences, {"threshold": "18.00", "inclusive": True, "enabled": True})
        monitor = self.fixture.build()
        self.assertEqual(monitor.alert_preferences(), preferences)
        self.assertEqual(len(self.fixture.notifications), 1)
        self.fixture.refresh(monitor, 5)
        self.assertCountEqual([(row["url"], row["price"]) for row in self.fixture.notifications[1:]],
                              [(PRODUCTS + "G6102", "18.00"), (PRODUCTS + "G6103", "18.00")])
        self.fixture.refresh(monitor, 10)
        self.assertEqual(len(self.fixture.notifications), 3)

    def test_disabling_alerts_cancels_pending_delivery_and_price_history_continues(self):
        monitor = self.fixture.build()
        self.fixture.delivery_results = [(False, "模拟 Windows 未接受")]
        self.fixture.store_rows = [item("G6201", 10)]
        self.fixture.refresh(monitor, 0)
        self.assertEqual(len(self.fixture.notifications), 1)

        monitor.set_alert_preferences("15", enabled=False)
        self.assertEqual(monitor.alerts()[0]["delivery"], "低价提醒已暂停")
        self.fixture.refresh(monitor, 5)
        self.assertEqual(len(self.fixture.notifications), 1)
        self.check_points(monitor, 2, "total", [(0, 10, "G6201"), (5, 10, "G6201")])

        monitor.set_alert_preferences("15")
        self.assertEqual(len(self.fixture.notifications), 1)
        self.fixture.refresh(monitor, 10)
        self.assertEqual(len(self.fixture.notifications), 2)
        self.assertNotEqual(self.fixture.notifications[0]["id"], self.fixture.notifications[1]["id"])

    def test_alert_rule_validation_leaves_settings_intact(self):
        monitor = self.fixture.build()
        preferences = monitor.set_alert_preferences("12.34", inclusive=True)
        for threshold in ("", "NaN", "Infinity", "-0.01", "1.234", "1000000000.01"):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                monitor.set_alert_preferences(threshold)
        self.assertEqual(monitor.alert_preferences(), preferences)

    def test_category_rules_persist_and_only_rearm_the_changed_category(self):
        monitor = self.fixture.build()
        initial = {
            1: {"threshold": "15.00", "inclusive": False, "enabled": True},
            2: {"threshold": "15.00", "inclusive": True, "enabled": True},
            3: {"threshold": "16.00", "inclusive": False, "enabled": False},
            4: {"threshold": "21.00", "inclusive": False, "enabled": True},
        }
        self.assertEqual(monitor.set_alert_preferences_by_tier(initial), initial)
        self.fixture.store_rows = [
            item("G6401", 15, tier=1),
            item("G6402", 15, tier=2),
            item("G6403", 14, tier=3),
            item("G6404", 20, title="ChatGPT Plus 购买后可用1天"),
            item("G6405", 2, title="ChatGPT Plus 购买后可用1天", stock=False),
        ]
        self.fixture.refresh(monitor, 0)
        self.assertCountEqual([alert["tier"] for alert in self.fixture.notifications], [2, 4])
        self.check_points(monitor, 3, "total", [(0, 14, "G6403")])
        self.check_points(monitor, 4, "total", [(0, 20, "G6404")])
        _, quotes = monitor.latest_round()
        self.assertEqual({row["tier"] for row in quotes}, {1, 2, 3, 4})
        self.assertCountEqual([row["url"] for row in monitor.saved_history(tier=4)],
                              [PRODUCTS + "G6404", PRODUCTS + "G6405"])

        head_rule = dict(initial[1], inclusive=True)
        expected = initial | {1: head_rule}
        invalid = {1: head_rule, 3: dict(initial[3], threshold="NaN")}
        with self.assertRaises(ValueError):
            monitor.set_alert_preferences_by_tier(invalid)
        self.assertEqual(monitor.alert_preferences_by_tier(), initial)
        self.assertEqual(monitor.set_alert_preferences_by_tier({1: head_rule}), expected)
        monitor = self.fixture.build()
        self.assertEqual(monitor.alert_preferences_by_tier(), expected)
        self.fixture.refresh(monitor, 5)
        self.assertEqual([alert["tier"] for alert in self.fixture.notifications[2:]], [1])

    def test_upgrade_preserves_notification_deduplication(self):
        with closing(sqlite3.connect(self.path / "monitor.sqlite3")) as db, db:
            db.execute("""CREATE TABLE market_alert_state(
                product_key TEXT PRIMARY KEY, in_stock INTEGER NOT NULL, price TEXT)""")
            for product, price in (("G6301", "12.00"), ("G6302", "15.00")):
                key = monitor_core.identity(dict(item(product, price), tier=2))
                db.execute("INSERT INTO market_alert_state VALUES(?,1,?)", (json.dumps(key), price))
        monitor = self.fixture.build()
        self.fixture.store_rows = [item("G6301", 12), item("G6302", 14)]
        self.fixture.refresh(monitor, 0)
        self.assertEqual([row["url"] for row in self.fixture.notifications], [PRODUCTS + "G6302"])

    def test_upgrade_old_db_preserves_samples_without_inventing_history(self):
        with closing(sqlite3.connect(self.path / "monitor.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE offers(
                    id INTEGER PRIMARY KEY, scope TEXT, url TEXT, variant TEXT, tier INTEGER,
                    title TEXT, price TEXT, currency TEXT, stock INTEGER, shop TEXT, source TEXT,
                    checked_at TEXT, source_time TEXT, listed_at TEXT, source_stale INTEGER,
                    seen INTEGER, change TEXT, min_qty REAL DEFAULT 1,
                    UNIQUE(scope,url,variant,tier));
                CREATE TABLE samples(
                    offer_id INTEGER, checked_at TEXT, price TEXT, currency TEXT, stock INTEGER,
                    UNIQUE(offer_id, checked_at));
            """)
            previous_time = (EPOCH - timedelta(minutes=2)).strftime("%Y-%m-%d %H:%M:%S")
            db.execute("""
                INSERT INTO offers VALUES (
                    1, ?, ?, '', 2, '5x Team 二车 上车后6小时踢', '12.00', 'CNY', 1, '测试店铺',
                    '店铺', ?, '', '', 0, 1, '首次记录', 1)
            """, (SHOP, PRODUCTS + "G4001", previous_time))
            db.execute("INSERT INTO samples VALUES (1, ?, '12.00', 'CNY', 1)", (previous_time,))
        monitor = self.fixture.build()
        self.assertEqual(monitor.alerts(), [])
        for metric in ("total", "hourly"):
            self.check_points(monitor, 2, metric, [])
        old = self.fixture.latest(monitor, "G4001")
        self.assertEqual(len(monitor.history(old)), 1)
        self.assertIn(monitor.history(old)[0]["hourly_price"], (None, ""))
        self.assertEqual(Decimal(str(monitor.history(old)[0]["price"])), Decimal("12"))

    def test_upgrade_existing_trend_adds_empty_qualifier_for_verified_points(self):
        bucket = int(EPOCH.timestamp())
        with closing(sqlite3.connect(self.path / "monitor.sqlite3")) as db, db:
            db.execute("""
                CREATE TABLE market_minimums(
                    tier INTEGER NOT NULL, metric TEXT NOT NULL, bucket INTEGER NOT NULL, value TEXT NOT NULL,
                    title TEXT NOT NULL, shop TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL,
                    observed_at REAL NOT NULL, PRIMARY KEY(tier,metric,bucket))
            """)
            db.execute("""INSERT INTO market_minimums VALUES
                (2,'total',?,'12.00','5x Team 二车','测试店铺','店铺',?,?)
            """, (bucket, PRODUCTS + "G4002", bucket))
        monitor = self.fixture.build()
        monitor.set_scan_interval_minutes(REFRESH_SECONDS // 60)
        self.check_points(monitor, 2, "total", [(0, 12, "G4002")])
        legacy, = monitor.trend(2, "total")
        self.assertEqual(legacy["cadence_seconds"], LEGACY_BUCKET_SECONDS)
        self.assertEqual(legacy["qualifier"], "")
        self.assertEqual(monitor.alerts(), [])

        self.fixture.store_rows = [item("G4002", 11)]
        self.fixture.refresh(monitor, 1)
        monitor = self.fixture.build()
        self.fixture.refresh(monitor, 2)
        self.fixture.refresh(monitor, 5)
        points = monitor.trend(2, "total")
        self.assertEqual([(p["bucket"], p["value"], p["cadence_seconds"]) for p in points], [
            (bucket, "12.00", LEGACY_BUCKET_SECONDS),
            (bucket + 1, "11.00", REFRESH_SECONDS),
            (bucket + REFRESH_SECONDS, "11.00", REFRESH_SECONDS),
        ])

    def test_trend_keeps_historical_cadence_when_scan_interval_changes(self):
        monitor = self.fixture.build()
        for minute, cadence, price in ((0, 5, 13), (1, 30, 14), (31, 30, 15),
                                       (43, 7, "15.50"), (50, 7, "15.75"),
                                       (95, 1440, 16), (96, 1, 17), (97, 1, 18)):
            monitor.set_scan_interval_minutes(cadence)
            self.fixture.store_rows = [item("G4003", price)]
            self.fixture.refresh(monitor, minute)

        start = int(EPOCH.timestamp())
        self.assertEqual([(point["bucket"] - start, point["value"], point["cadence_seconds"])
                          for point in monitor.trend(2, "total")],
                         [(0, "13.00", 300), (1, "14.00", 1800), (1800, "15.00", 1800),
                          (2580, "15.50", 420), (3000, "15.75", 420),
                          (5700, "16.00", 86400), (5760, "17.00", 60), (5820, "18.00", 60)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
