"""Exercise the desktop scan clock and settings with Tk and a fake worker."""

import gc
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from monitor_core import Monitor
from monitor_ui import DesktopMonitor


class ScanIntervalUITests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.monitor = Monitor(folder, starter_shops=())
        self.addCleanup(self.monitor.close)
        try:
            self.window = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display unavailable")
        self.addCleanup(self._close_window)
        self.clock = Mock(return_value=1000)
        self.enterContext(patch("monitor_ui.monotonic", self.clock))
        self.worker = self.enterContext(patch("monitor_ui.Thread"))
        callbacks = {}
        after = self.window.after

        def capture_after(delay, callback=None, *args):
            name = getattr(callback, "__name__", "")
            if name in ("_start_refresh", "_tick"):
                callbacks[name] = callback
                return None
            return after(delay, callback, *args)

        self.enterContext(patch.object(self.window, "after", side_effect=capture_after))
        self.ui = DesktopMonitor(self.window, self.monitor)
        self.startup = callbacks["_start_refresh"]
        self.tick = callbacks["_tick"]

    def _close_window(self):
        self.window.update_idletasks()
        for timer in self.window.tk.splitlist(self.window.tk.call("after", "info")):
            self.window.tk.call("after", "cancel", timer)
        self.window.destroy()
        self.ui = self.window = None
        self.startup = self.tick = None
        gc.collect()

    def _finish_round(self):
        self.ui.events.put(("done", "采样结束"))
        self.tick()

    def test_save_interval_from_header_and_keep_last_good_setting_on_invalid_input(self):
        self.assertEqual(self.ui.scan_interval_label.get(), "间隔 30 分钟")
        width, height = self.window.minsize()
        self.window.geometry(f"{width}x{height}")
        self.window.update()
        self.ui.scan_interval_button.invoke()
        self.window.update()
        self.assertEqual(self.ui.tabs.select(), str(self.ui.status_page))
        self.assertTrue(self.ui.save_scan_interval.winfo_ismapped())
        refresh = self.ui.refresh_button
        self.assertLessEqual(refresh.winfo_rootx() + refresh.winfo_width(),
                             self.window.winfo_rootx() + width)

        self.ui.scan_interval_input.set("2.5")
        self.ui.save_scan_interval.invoke()
        self.assertIn("整数", self.ui.scan_interval_message.get())
        self.assertEqual(self.monitor.scan_interval_minutes(), 30)
        self.assertEqual(self.ui.scan_interval_label.get(), "间隔 30 分钟")

        self.ui.scan_interval_input.set(" 60 ")
        self.ui.save_scan_interval.invoke()
        self.assertEqual(self.monitor.scan_interval_minutes(), 60)
        self.assertEqual(self.ui.scan_interval_label.get(), "间隔 60 分钟")
        self.assertEqual(self.ui.scan_interval_input.get(), "60")
        self.worker.assert_not_called()

    def test_default_waits_half_an_hour_from_the_scan_start_and_manual_refresh_still_works(self):
        self.startup()
        self.clock.return_value = 1300
        self._finish_round()
        self.assertEqual(self.ui.next_refresh.get(), "距下次刷新 25:00")
        self.clock.return_value = 2799
        self.tick()
        self.worker.assert_called_once()
        self.assertEqual(self.ui.next_refresh.get(), "距下次刷新 00:01")
        self.clock.return_value = 2800
        self.tick()
        self.tick()
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.ui.next_refresh.get(), "正在采样")

        self._finish_round()
        self.ui.auto_refresh_check.invoke()
        self.clock.return_value = 4600
        self.tick()
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.ui.next_refresh.get(), "自动刷新已暂停")
        self.ui.refresh_button.invoke()
        self.assertEqual(self.worker.call_count, 3)

    def test_interval_changes_recalculate_the_deadline_without_overlapping_a_scan(self):
        self.startup()
        self.clock.return_value = 1600
        self.ui.scan_interval_input.set("5")
        self.ui.save_scan_interval.invoke()
        self.worker.assert_called_once()
        self._finish_round()
        self.assertEqual(self.worker.call_count, 2)

        self._finish_round()
        self.clock.return_value = 1780
        self.ui.scan_interval_input.set("120")
        self.ui.save_scan_interval.invoke()
        self.assertEqual(self.ui.next_refresh.get(), "距下次刷新 01:57:00")
        self.assertEqual(self.worker.call_count, 2)


if __name__ == "__main__":
    unittest.main()
