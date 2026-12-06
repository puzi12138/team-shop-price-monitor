"""Desktop quote updates retain the selected Treeview items as a scan progresses."""

import gc
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from monitor_ui import DesktopMonitor
from qa_features import Fixture, item


class QuoteViewTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.fixture = Fixture(Path(directory))
        self.monitor = self.fixture.build()
        self.addCleanup(self.monitor.close)
        try:
            self.window = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display unavailable")
        self.addCleanup(self._close_window)
        self.tick = DesktopMonitor._tick
        self.enterContext(patch.object(DesktopMonitor, "_start_refresh"))
        self.enterContext(patch.object(DesktopMonitor, "_tick"))
        self.fixture.store_rows = [item("G9991", 8), item("G9992", 10), item("G9993", 12)]
        self.fixture.refresh(self.monitor, 0)
        self.ui = DesktopMonitor(self.window, self.monitor)

    def _close_window(self):
        for pending in self.window.tk.splitlist(self.window.tk.call("after", "info")):
            self.window.tk.call("after", "cancel", pending)
        self.window.destroy()
        self.ui = None
        self.window = None
        gc.collect()

    def _items(self):
        return {
            self.ui.quote_rows[entry]["url"].rsplit("/", 1)[-1]: entry
            for entry in self.ui.quote_table.get_children()
        }

    def test_updates_keep_selection_order_and_stripes(self):
        self.ui._show_trend_quotes(2, "total")
        table = self.ui.quote_table
        before = self._items()
        self.assertEqual(list(before), ["G9991", "G9992", "G9993"])
        self.assertEqual(table.selection(), (before["G9991"],))
        table.selection_set(before["G9992"])
        table.focus(before["G9992"])

        self.fixture.store_rows = [item("G9991", 8), item("G9992", 7, stock=False), item("G9994", 9)]
        self.fixture.refresh(self.monitor, 5)
        self.assertTrue(self.ui._reload_quotes())
        after = self._items()
        self.assertEqual(list(after), ["G9992", "G9991", "G9994"])
        self.assertEqual(after["G9991"], before["G9991"])
        self.assertEqual(after["G9992"], before["G9992"])
        self.assertEqual(table.selection(), (after["G9992"],))
        self.assertEqual(table.focus(), after["G9992"])
        self.assertEqual(tuple(table.item(after["G9992"], "tags")), ("unconfirmed",))
        self.assertEqual(tuple(table.item(after["G9991"], "tags")), ("alternate", "available"))
        self.assertEqual(table.set(after["G9992"], "total_price"), "¥7.00")
        self.assertFalse(table.exists(before["G9993"]))

        self.ui.search.set("G9994")
        self.assertEqual(list(self._items()), ["G9994"])
        self.assertFalse(table.selection())
        self.assertEqual(self.ui.quote_selected_title.get(), "选择一条报价")

    def test_unchanged_poll_skips_quote_row_rebuild(self):
        result = self.monitor.latest_round()
        read = Mock(side_effect=(("first", result), ("first", None)))
        with patch.object(self.monitor, "latest_round_if_changed", read, create=True):
            self.assertFalse(self.ui.quotes)
            self.assertTrue(self.ui._reload_quotes())
            table = self.ui.quote_table
            before = table.get_children()
            with patch.object(self.ui, "_render_quotes", side_effect=AssertionError("unchanged quote table rendered")):
                self.assertFalse(self.ui._reload_quotes())
            self.assertEqual(table.get_children(), before)
            self.assertEqual([call.args for call in read.call_args_list], [(None,), ("first",)])

    def test_reported_shop_results_render_on_the_next_ui_tick(self):
        self.ui._show_trend_quotes(2, "total")
        self.window.update()
        with patch.object(self.ui, "_reload_quotes") as reload_quotes:
            self.ui.last_quote_poll = monotonic()
            self.ui.refreshing = True
            self.ui.events.put(("report", "已尝试 1/2 家店铺"))
            self.ui.events.put(("report", "已尝试 2/2 家店铺"))
            self.tick(self.ui)
            reload_quotes.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
