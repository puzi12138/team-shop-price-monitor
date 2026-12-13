"""Checks that the desktop source controls recognize PriceMemo records."""

import unittest

from monitor_ui import _source_time
from price_history_view import SOURCES


class PriceMemoSourceUITests(unittest.TestCase):
    def test_price_memo_is_available_in_quote_and_history_source_filters(self):
        self.assertEqual(SOURCES["PriceMemo"], "PriceMemo")
        self.assertEqual(set(SOURCES.values()), {None, "店铺", "PriceAI", "PriceMemo"})

    def test_source_record_time_is_rendered_for_price_memo(self):
        row = {"source": "PriceMemo", "source_time": "2026-12-13T12:34:56+00:00"}
        self.assertEqual(_source_time(row), "2026-12-13 20:34:56")

    def test_other_store_records_do_not_get_a_aggregator_timestamp(self):
        row = {"source": "店铺", "source_time": "2026-12-13T12:34:56+00:00"}
        self.assertEqual(_source_time(row), "")


if __name__ == "__main__":
    unittest.main()
