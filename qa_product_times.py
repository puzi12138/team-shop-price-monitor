"""Verify that source product dates and locally observed changes stay distinct."""

import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_features import EPOCH, PRODUCTS, SHOP, Fixture, item
from shop_catalog import _offer_16688, _structured_offers


def checked_at(minutes):
    return (EPOCH + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


class ProductUpdateTimeTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.fixture = Fixture(self.folder)

    def test_catalog_normalizes_explicit_time_and_separates_creation(self):
        details = {"name": "二车", "price": "5.90", "create_time": 1796266800}
        url = PRODUCTS + "G1001"
        offer = _offer_16688(details, "店铺", SHOP, url)
        self.assertNotIn("product_updated_at", offer)
        self.assertIn("listed_at", offer)
        for raw in (1796266800, "1796266800000", "2026-12-03T11:00:00+08:00"):
            with self.subTest(raw=raw):
                offer = _offer_16688(dict(details, update_time=raw), "店铺", SHOP, url)
                self.assertEqual(offer["product_updated_at"], "2026-12-03T03:00:00+00:00")
        for raw in (True, "2026-12-03 11:00:00", "2026-12-03", "0001-01-01T00:00:00Z", float("inf")):
            with self.subTest(raw=raw):
                offer = _offer_16688(dict(details, update_time=raw), "店铺", SHOP, url)
                self.assertNotIn("product_updated_at", offer)

    def test_structured_product_date_belongs_to_the_matching_product(self):
        product_url = "https://store.example/listing/123"
        offering = {"@type": "Offer", "price": "6", "priceCurrency": "CNY",
                    "dateModified": "2026-12-02T11:00:00+08:00"}
        product = {"@type": "Product", "name": "二车", "url": product_url, "offers": offering}
        self.assertNotIn("product_updated_at", _structured_offers(product, product_url, "店")[product_url])
        product["dateModified"] = "2026-12-03T11:00:00+08:00"
        rows = _structured_offers(product, product_url, "店")
        self.assertEqual(rows[product_url]["product_updated_at"], "2026-12-03T03:00:00+00:00")

    def test_current_and_saved_samples_keep_distinct_source_and_observation_times(self):
        monitor = self.fixture.build()
        stamp = "2026-12-03T02:45:00+00:00"
        self.fixture.store_rows = [
            dict(item("G2001", 6), product_updated_at=stamp),
            item("G2002", 8),
        ]
        self.fixture.aggregate_rows = [item("G2001", 6), item("G2002", 8)]
        self.fixture.refresh(monitor, 0)
        direct = self.fixture.latest(monitor, "G2001")
        self.assertEqual(direct["product_updated_at"], stamp)
        self.assertIsNone(direct["observed_change_at"])
        aggregate = self.fixture.latest(monitor, "G2001", "PriceAI")
        self.assertEqual(aggregate["product_updated_at"], stamp)
        unreported = self.fixture.latest(monitor, "G2002", "PriceAI")
        self.assertTrue(unreported["source_time"])
        self.assertIsNone(unreported["product_updated_at"])

        self.fixture.store_rows = [item("G2001", 6, quantity=2)]
        self.fixture.aggregate_rows = []
        self.fixture.refresh(monitor, 5)
        self.fixture.refresh(monitor, 10)
        current = self.fixture.latest(monitor, "G2001")
        self.assertEqual(current["observed_change_at"], checked_at(5))
        self.assertIsNone(current["product_updated_at"])
        history = monitor.history(current)
        self.assertEqual([row["observed_change_at"] for row in history], [None, checked_at(5), None])
        self.assertEqual([row["product_updated_at"] for row in history], [None, None, stamp])
        listed = monitor.saved_history(tier=2, source="店铺", search="G2001")
        self.assertEqual([r["observed_change_at"] for r in listed], [None, checked_at(5), None])

    def test_unknown_stock_or_cross_currency_price_does_not_count_as_change(self):
        monitor = self.fixture.build()
        for minute, price, currency, stock in (
            (0, 7.00, "CNY", True), (5, None, "CNY", None), (10, 8.00, "USD", True),
            (15, 8.00, "CNY", True), (20, 8.00, "CNY", False), (25, 8.00, "CNY", None),
        ):
            self.fixture.store_rows = [item("G3001", price, stock=stock, currency=currency)]
            self.fixture.refresh(monitor, minute)
        current = self.fixture.latest(monitor, "G3001")
        self.assertEqual(current["observed_change_at"], checked_at(20))
        events = [r["observed_change_at"] for r in monitor.history(current) if r["observed_change_at"]]
        self.assertEqual(events, [checked_at(20)])

    def test_upgrade_recovers_observed_changes_only(self):
        monitor = self.fixture.build()
        for minute, price in ((0, 9), (5, 9), (10, 8), (15, 8)):
            self.fixture.store_rows = [item("G4001", price)]
            self.fixture.refresh(monitor, minute)
        monitor.close()
        with closing(sqlite3.connect(self.folder / "monitor.sqlite3")) as db, db:
            for table in ("offers", "samples"):
                db.execute(f"ALTER TABLE {table} DROP COLUMN product_updated_at")
                db.execute(f"ALTER TABLE {table} DROP COLUMN observed_change_at")

        upgraded = self.fixture.build()
        row = self.fixture.latest(upgraded, "G4001")
        self.assertEqual(row["observed_change_at"], checked_at(10))
        self.assertIsNone(row["product_updated_at"])
        self.assertEqual([r["observed_change_at"] for r in upgraded.history(row)],
                         [None, checked_at(10), None, None])
        self.assertTrue(all(r["product_updated_at"] is None for r in upgraded.history(row)))


if __name__ == "__main__":
    unittest.main()
