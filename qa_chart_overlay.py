"""Exercise the four-curve dashboard on the platform Tk runtime."""

from datetime import datetime, timedelta
import gc
from types import SimpleNamespace
from unittest.mock import patch
import tkinter as tk
import unittest


from market_metrics import REFRESH_SECONDS
import trend_view as chart


class DecemberClock(datetime):
    current = datetime(2026, 12, 3, 18, 20, tzinfo=chart.BEIJING)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz)


BASE = int(datetime(2026, 12, 3, 17, 40, tzinfo=chart.BEIJING).timestamp())


def quote(tier, minute, value, pending=False):
    bucket = BASE + minute * 60
    return dict(bucket=bucket, value=str(value), checked_at=chart._beijing_time(bucket + 44).isoformat(),
                title=f"{tier} 车测试商品", shop=f"{tier} 号店", source="店铺",
                url=f"https://shop.example/{tier}/{minute}", qualifier=chart.PENDING_LABEL if pending else "")


class MenuStub:
    def __init__(self, *args, **kwargs):
        self.items = {}

    def add_command(self, label, command):
        self.items[label] = command

    def tk_popup(self, x, y):
        pass

    def grab_release(self):
        pass


class TrendDashboardTests(unittest.TestCase):
    def setUp(self):
        self.launch = []
        self.options = []
        self.rows = {
            (1, "total"): [quote(1, 0, 14.3), quote(1, 2, 14.1), quote(1, 6, 12.5)],
            (2, "total"): [
                quote(2, 0, 14.3), quote(2, 2, 15, True),
                quote(2, 6, 14), quote(2, 8, 13),
            ],
            (3, "total"): [quote(3, 0, 14.3), quote(3, 2, 15), quote(3, 4, 16), quote(3, 6, 17)],
            (4, "total"): [],
            (1, "hourly"): [quote(1, 2, 3.2)],
            (2, "hourly"): [quote(2, 2, 3.5)],
            (3, "hourly"): [],
            (4, "hourly"): [],
        }
        self.clock = patch.object(chart, "datetime", DecemberClock)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.window = tk.Tk()
        self.window.geometry("1010x650+2+2")
        self.addCleanup(self.close_window)
        self.build_view()

    def close_window(self):
        for pending in self.window.tk.splitlist(self.window.tk.call("after", "info")):
            self.window.tk.call("after", "cancel", pending)
        self.window.destroy()
        self.view = self.canvas = self.window = None
        # Tcl objects must be finalized on the thread that created the window.
        gc.collect()

    def build_view(self, **options):
        self.view = chart.TrendView(self.window, self.query, round, self.launch.append, self.show_quote, **options)
        self.view.pack(fill="both", expand=True)
        self.window.update()
        self.view.reload()
        self.canvas = self.view.canvas

    def query(self, tier, metric):
        rows = self.rows[(tier, metric)]
        if isinstance(rows, Exception):
            raise rows
        return rows

    def show_quote(self, tier, metric):
        self.options.append((tier, metric))

    def event(self, minute, value):
        return SimpleNamespace(x=self.view._x(BASE + minute * 60), y=self.view._y(value), x_root=100, y_root=100)

    def test_shared_axis_and_independent_gaps(self):
        self.assertEqual(len(self.canvas.find_withtag("series-1")), 1)
        self.assertEqual(len(self.canvas.find_withtag("point-1")), 3)
        self.assertEqual(len(self.canvas.find_withtag("series-2")), 2)
        self.assertEqual(len(self.canvas.find_withtag("series-3")), 1)
        second = self.canvas.find_withtag("series-2")[0]
        third = self.canvas.find_withtag("series-3")[0]
        self.assertEqual(self.canvas.coords(second)[:4], self.canvas.coords(third)[:4])
        self.assertEqual(self.canvas.itemcget(second, "fill"), chart.SERIES[2]["ink"])
        self.assertEqual(self.canvas.itemcget(third, "fill"), chart.SERIES[3]["ink"])
        self.assertFalse(self.canvas.itemcget(third, "dash"))
        shared = self.canvas.find_withtag("shared-series")
        self.assertEqual(len(shared), 2)
        self.assertEqual([self.canvas.itemcget(stroke, "fill") for stroke in shared],
                         [chart.SERIES[tier]["ink"] for tier in (2, 3)])
        self.assertEqual(self.canvas.coords(shared[0]), self.canvas.coords(second)[:4])
        self.assertTrue(self.canvas.find_withtag("qualifier-legend"))
        self.assertIn("17:48", self.view.summary[2][1].get())
        self.assertIn("17:46", self.view.summary[3][1].get())
        self.assertIn("17:46", self.view.summary[1][1].get())

    def test_five_minute_series_keeps_legacy_spacing_and_marks_missing_samples(self):
        first = dict(quote(2, 8, 12), bucket=BASE + 8 * 60 + 1, cadence_seconds=REFRESH_SECONDS)
        points = [quote(2, minute, 14) for minute in (0, 2, 6, 8)]
        points.extend([first, *(dict(quote(2, minute, 14), cadence_seconds=REFRESH_SECONDS)
                                for minute in (10, 15, 25, 30))])
        self.rows[(2, "total")] = points
        self.rows[(3, "total")] = [dict(quote(3, minute, 16), cadence_seconds=REFRESH_SECONDS)
                                   for minute in (10, 20, 25)]
        self.view.reload()

        def line_x(tag):
            return [self.canvas.coords(line)[::2] for line in self.canvas.find_withtag(tag)]

        self.assertEqual(line_x("series-2"), [
            [self.view._x(BASE + offset) for offset in offsets]
            for offsets in ((0, 120), (360, 480, 481, 600, 900), (1500, 1800))
        ])
        self.assertEqual(line_x("series-gap-2"), [
            [self.view._x(BASE + offset) for offset in offsets]
            for offsets in ((120, 360), (900, 1500))
        ])
        self.assertEqual(line_x("series-3"), [[self.view._x(BASE + offset) for offset in (1200, 1500)]])
        self.assertEqual(line_x("series-gap-3"), [[self.view._x(BASE + offset) for offset in (600, 1200)]])

    def test_half_hour_series_marks_missing_round_and_connects_consecutive_rounds(self):
        self.rows[(4, "total")] = [dict(quote(4, minute, price), cadence_seconds=1800)
                                    for minute, price in ((-85, 85), (-55, 90), (5, 95), (35, 100))]
        self.view.range_buttons["近 3 小时"].invoke()
        self.view.readouts[4].selector.invoke()

        first, last = self.canvas.find_withtag("series-4")
        gap, = self.canvas.find_withtag("series-gap-4")
        self.assertEqual(self.canvas.coords(first)[::2], [self.view._x(BASE - minute * 60) for minute in (85, 55)])
        self.assertEqual(self.canvas.coords(last)[::2], [self.view._x(BASE + minute * 60) for minute in (5, 35)])
        self.assertEqual(self.canvas.coords(gap), self.canvas.coords(first)[-2:] + self.canvas.coords(last)[:2])
        self.assertTrue(self.canvas.itemcget(gap, "dash"))
        self.assertEqual(self.view.shared_gaps, [(BASE - 25 * 60, BASE + 5 * 60)])

    def test_shorter_interval_reveals_gap_within_older_long_window(self):
        self.rows[(4, "total")] = [dict(quote(4, 0, 95), cadence_seconds=1800),
                                    *(dict(quote(4, minute, 95), cadence_seconds=REFRESH_SECONDS)
                                      for minute in (5, 15, 20))]
        self.view.reload()
        self.view.readouts[4].selector.invoke()

        self.assertTrue(self.canvas.find_withtag("series-gap-4"))
        self.assertEqual(self.view.shared_gaps, [(BASE + 10 * 60, BASE + 15 * 60)])

    def test_seven_minute_interval_allows_single_bucket_completion_shift(self):
        consecutive = (-30, -23, -15, -8)
        self.rows[(4, "total")] = [dict(quote(4, minute, 95), cadence_seconds=420)
                                    for minute in (*consecutive, 6)]
        self.view.reload()
        self.view.readouts[4].selector.invoke()

        line, = self.canvas.find_withtag("series-4")
        self.assertEqual(self.canvas.coords(line)[::2], [self.view._x(BASE + minute * 60) for minute in consecutive])
        self.assertEqual(self.view.shared_gaps, [(BASE - 60, BASE + 6 * 60)])

    def test_four_curves_join_real_endpoints_and_leave_gap_without_quotes(self):
        minutes = (-45, -43, 15, 17)
        for tier in chart.SERIES:
            self.rows[(tier, "total")] = [quote(tier, minute, 10 * tier + i)
                                          for i, minute in enumerate(minutes)]
        self.view.range_buttons["近 3 小时"].invoke()
        self.assertEqual(self.view.visible_times, [BASE + minute * 60 for minute in minutes])
        label, = self.canvas.find_withtag("gap-label")
        self.assertEqual(self.canvas.itemcget(label, "text"), "暂无记录")
        self.assertLess(self.view._x(BASE - 43 * 60), self.canvas.coords(label)[0])
        self.assertLess(self.canvas.coords(label)[0], self.view._x(BASE + 15 * 60))
        gap_midpoint = -14
        for tier in chart.SERIES:
            with self.subTest(tier=tier):
                first, last = self.canvas.find_withtag(f"series-{tier}")
                gap, = self.canvas.find_withtag(f"series-gap-{tier}")
                self.assertEqual(self.canvas.coords(gap),
                                 self.canvas.coords(first)[-2:] + self.canvas.coords(last)[:2])
                self.assertFalse(self.canvas.itemcget(first, "dash"))
                self.assertTrue(self.canvas.itemcget(gap, "dash"))
                self.assertNotEqual(self.canvas.itemcget(first, "fill"), self.canvas.itemcget(gap, "fill"))
                self.assertEqual(len(self.canvas.find_withtag(f"point-{tier}")), len(minutes))
                self.view._open_point(self.event(gap_midpoint, 10 * tier + 1.5))
        self.assertEqual(self.launch, [])
        self.assertIsNone(self.view.point_menu)

        self.view._hover(self.event(gap_midpoint, 21.5))
        item, = self.canvas.find_withtag("hover-gap")
        value = self.canvas.itemcget(item, "text")
        self.assertIn("暂无记录", value)
        self.assertNotIn("¥", value)
        self.assertFalse(self.canvas.find_withtag("hover-offer"))
        self.view._open_point(self.event(15, 42))
        self.assertEqual(self.launch, ["https://shop.example/4/15"])

    def test_missing_five_minute_slot_does_not_snap_to_nearby_record(self):
        self.rows[(4, "total")] = [dict(quote(4, minute, 95), cadence_seconds=REFRESH_SECONDS)
                                    for minute in (-10, -5, 5, 10)]
        self.view.reload(reset=True)
        self.view.readouts[4].selector.invoke()
        self.assertTrue(self.canvas.find_withtag("series-gap-4"))
        missing, observed = self.event(0, 95), self.event(5, 95)
        self.assertLess(abs(missing.x - observed.x), 14)

        self.view._hover(missing)
        item, = self.canvas.find_withtag("hover-gap")
        self.assertIn("暂无记录", self.canvas.itemcget(item, "text"))
        self.view._open_point(missing)
        self.assertEqual(self.launch, [])
        self.assertIsNone(self.view.point_menu)

        self.view._hover(observed)
        item, = self.canvas.find_withtag("hover-tier-4")
        self.assertIn("¥95.00", self.canvas.itemcget(item, "text"))
        self.view._open_point(observed)
        self.assertEqual(self.launch, ["https://shop.example/4/5"])

    def test_hover_shows_observed_tiers_and_marks_missing_tiers(self):
        self.view._hover(self.event(2, 15))
        for tier, name in ((2, "二车"), (3, "三车")):
            line = self.canvas.find_withtag(f"hover-tier-{tier}")[0]
            self.assertIn(f"{name}  ¥15.00", self.canvas.itemcget(line, "text"))
        self.assertIn(chart.PENDING_LABEL,
                      self.canvas.itemcget(self.canvas.find_withtag("hover-tier-2")[0], "text"))
        self.view._hover(self.event(4, 16))
        self.assertIn("暂无记录", self.canvas.itemcget(self.canvas.find_withtag("hover-tier-2")[0], "text"))
        self.assertIn("暂无记录", self.canvas.itemcget(self.canvas.find_withtag("hover-tier-4")[0], "text"))
        self.assertIn("¥16.00", self.canvas.itemcget(self.canvas.find_withtag("hover-tier-3")[0], "text"))
        self.assertFalse(self.canvas.find_withtag("hover-gap"))

    def test_open_product_choices_and_quote_filter(self):
        menu = MenuStub()
        with patch.object(chart.tk, "Menu", return_value=menu):
            self.view._open_point(self.event(0, 14.3))
        self.assertEqual(self.launch, [])
        self.assertEqual(list(menu.items), ["打开头车商品 · ¥14.30", "打开二车商品 · ¥14.30", "打开三车商品 · ¥14.30"])
        menu.items["打开三车商品 · ¥14.30"]()
        self.view._open_point(self.event(8, 13))
        self.assertEqual(self.launch, ["https://shop.example/3/0", "https://shop.example/2/8"])
        self.view._show_quotes()
        self.view._show_quotes(2)
        self.view.metric.set(chart.HOURLY_LABEL)
        self.view._show_quotes(3)
        self.assertEqual(self.options, [(None, "total"), (2, "total"), (3, "hourly")])

    def test_right_click_only_offers_blocking_for_real_points_and_keeps_variants(self):
        self.assertFalse(self.canvas.bind("<Button-3>"))
        blocked = []
        self.view.destroy()
        row = self.rows[(3, "total")][0]
        row["variant"] = "plan:trial"
        self.build_view(block_offer=blocked.append)
        menu = MenuStub()
        event = self.event(0, 14.3)
        with patch.object(chart.tk, "Menu", return_value=menu):
            self.canvas.event_generate("<Button-3>", x=round(event.x), y=round(event.y))
        self.assertEqual(list(menu.items), [
            "拉黑商品 · 头车 ¥14.30 · 1 号店",
            "拉黑商品 · 二车 ¥14.30 · 2 号店",
            "拉黑商品 · 三车 ¥14.30 · 3 号店",
        ])
        self.assertFalse(blocked)
        menu.items["拉黑商品 · 三车 ¥14.30 · 3 号店"]()
        self.assertEqual(blocked, [dict(row, tier=3)])
        self.assertIsNot(blocked[0], row)

        self.view.scope.set("三车")
        self.rows[(3, "total")] = [quote(3, 0, 14.3), quote(3, 4, 14.3)]
        self.view.reload()
        with patch.object(self.view, "_show_point_menu") as show:
            self.view._block_point(self.event(1, 14.3))
            self.view._block_point(self.event(2, 14.3))
            show.assert_not_called()

    def test_metric_zoom_partial_error_and_narrow_window(self):
        self.view.metric.set(chart.HOURLY_LABEL)
        self.view.reload(reset=True)
        self.assertEqual(self.view.summary[2][0].get(), "¥3.50/小时")
        self.assertEqual(self.view.summary[1][0].get(), "¥3.20/小时")
        self.assertEqual(self.view.summary[3][0].get(), "暂无记录")
        self.assertTrue(self.canvas.find_withtag("point-2"))
        self.assertFalse(self.canvas.find_withtag("point-3"))
        self.view._zoom(.5)
        self.assertNotEqual(self.view.visible_range, self.view.full_range)
        self.view.reload()
        self.assertNotEqual(self.view.visible_range, self.view.full_range)
        self.window.geometry("620x435")
        self.window.update()
        self.view._draw()
        self.assertIsNotNone(self.view.plot_bounds)
        self.assertTrue(self.canvas.find_withtag("point-2"))
        self.rows[(3, "hourly")] = RuntimeError("failed")
        self.view.reload()
        self.assertEqual(self.view.summary[3][1].get(), "趋势记录读取失败")
        self.assertTrue(self.canvas.find_withtag("point-2"))

    def test_period_and_metric_preserve_independent_empty_and_single_point_states(self):
        self.rows[(4, "total")] = [quote(4, minute, 101) for minute in (-90, -30)]
        self.rows[(4, "hourly")] = [quote(4, 4, 1.50)]
        self.rows[(3, "hourly")] = [quote(3, minute, 1.80) for minute in (-6, 18)]
        self.view.reload(reset=True)
        self.assertTrue(self.canvas.find_withtag("series-gap-4"))
        self.view.range_buttons["近 1 小时"].invoke()
        self.assertEqual(self.view.summary[4][0].get(), "暂无记录")
        self.assertFalse(self.canvas.find_withtag("series-gap-4"))
        self.assertFalse(self.canvas.find_withtag("point-4"))
        self.assertTrue(self.canvas.find_withtag("point-1"))

        self.view.readouts[4].selector.invoke()
        item, = self.canvas.find_withtag("chart-empty")
        self.assertIn("暂无记录", self.canvas.itemcget(item, "text"))
        self.assertFalse(self.canvas.find_withtag("point"))
        self.view.range_buttons["近 3 小时"].invoke()
        self.assertTrue(self.canvas.find_withtag("series-gap-4"))
        self.view.metric_buttons[chart.HOURLY_LABEL].invoke()
        self.assertEqual(self.view.summary[4][0].get(), "¥1.50/小时")
        self.assertEqual(len(self.canvas.find_withtag("point-4")), 1)
        self.assertFalse(self.canvas.find_withtag("series-4"))
        self.assertFalse(self.canvas.find_withtag("series-gap-4"))
        self.view._open_point(self.event(4, 1.50))
        self.assertEqual(self.launch, ["https://shop.example/4/4"])
        self.view.readouts[4].selector.invoke()
        self.assertTrue(self.canvas.find_withtag("series-gap-3"))

        for tier in chart.SERIES:
            self.rows[(tier, "hourly")] = []
        self.view.reload()
        item, = self.canvas.find_withtag("chart-empty")
        self.assertIn("暂无记录", self.canvas.itemcget(item, "text"))
        self.assertFalse(self.canvas.find_withtag("point"))
        self.assertFalse(self.canvas.find_withtag("series-gap"))
        self.assertFalse(self.view.visible_times)

    def test_saved_target_guides_group_equal_values_and_keep_total_price_scale(self):
        limits = self.view.price_range
        self.view.set_alert_targets({1: "14.50", 2: "14.50", 3: "14.51", 4: "100.00"})
        top, bottom = self.canvas.find_withtag("alert-target")
        top_label, bottom_label = self.canvas.find_withtag("alert-target-label")
        self.assertEqual(self.canvas.itemcget(bottom_label, "text"), "头车·二车  ¥14.50")
        self.assertEqual(self.canvas.itemcget(top_label, "text"), "三车  ¥14.51")
        self.assertTrue(self.canvas.itemcget(bottom, "dash"))
        self.assertAlmostEqual(self.canvas.coords(bottom)[1], self.view._y(14.50))
        self.assertAlmostEqual(self.canvas.coords(top)[1], self.view._y(14.51))
        self.assertLessEqual(self.canvas.bbox(top_label)[3], self.canvas.bbox(bottom_label)[1])
        self.assertEqual(self.view.price_range, limits)
        self.view.set_alert_targets({2: limits[1], 4: None})
        self.assertTrue(self.canvas.find_withtag("alert-target"))
        self.view.set_alert_targets({4: "100.00"})
        self.assertFalse(self.canvas.find_withtag("alert-target"))
        self.assertEqual(self.view.price_range, limits)

        self.view.metric_buttons[chart.HOURLY_LABEL].invoke()
        self.view.set_alert_targets({1: "3.30"})
        self.assertFalse(self.canvas.find_withtag("alert-target"))
        self.view.metric_buttons[chart.TOTAL_LABEL].invoke()
        self.view.set_alert_targets({2: "14.50"})
        self.assertTrue(self.canvas.find_withtag("alert-target"))
        self.view.set_alert_targets({})
        self.assertFalse(self.canvas.find_withtag("alert-target"))

    def test_plus_focus_and_team_comparison_recalculate_scale_and_actions(self):
        self.rows[(4, "total")] = [quote(4, 2, 150), quote(4, 4, 160)]
        self.view.reload()
        self.assertGreaterEqual(self.view.price_range[1], 160)
        point, _ = self.canvas.find_withtag("point-4")
        self.assertEqual(self.canvas.type(point), "polygon")
        self.assertEqual(self.view.summary[4][0].get(), "¥160.00")

        self.view.readouts[4].selector.invoke()
        self.assertEqual(self.view.scope.get(), "Plus")
        self.assertFalse(self.canvas.find_withtag("series-1"))
        self.assertTrue(self.canvas.find_withtag("series-4"))
        self.assertGreaterEqual(self.view.price_range[0], 140)
        self.view._hover(self.event(4, 160))
        self.assertTrue(self.canvas.find_withtag("hover-tier-4"))
        self.assertFalse(self.canvas.find_withtag("hover-tier-3"))
        self.view._open_point(self.event(4, 160))
        self.assertEqual(self.launch, ["https://shop.example/4/4"])
        self.view._show_quotes()
        self.assertEqual(self.options, [(4, "total")])

        self.view.scope_picker.set(chart.TEAM_CURVES)
        self.view.scope_picker.event_generate("<<ComboboxSelected>>")
        self.assertLess(self.view.price_range[1], 20)
        self.assertTrue(self.canvas.find_withtag("series-3"))
        self.assertFalse(self.canvas.find_withtag("series-4"))
        self.view.readouts[4].selector.invoke()
        self.view.readouts[4].selector.invoke()
        self.assertEqual(self.view.scope.get(), chart.ALL_CURVES)

    def test_period_buttons_filter_records_and_fit_the_window(self):
        self.rows[(1, "total")] = [quote(1, minute, 16) for minute in (-561, -560, -21, -20, 0, 41)]
        self.view.reload()
        self.assertEqual(self.view.period.get(), chart.DEFAULT_PERIOD)
        self.assertEqual(self.view.full_range[1] - self.view.full_range[0], 10 * 3600)
        self.assertEqual(sorted(self.view.series_data[1]), [BASE + minute * 60 for minute in (-560, -21, -20, 0)])

        hourly = self.view.range_buttons["近 1 小时"]
        hourly.invoke()
        self.assertTrue(hourly.instate(["selected"]))
        self.assertFalse(self.view.range_buttons[chart.DEFAULT_PERIOD].instate(["selected"]))
        self.assertEqual(self.view.full_range[1] - self.view.full_range[0], 3600)
        self.assertEqual(sorted(self.view.series_data[1]), [BASE - 20 * 60, BASE])

        for width in (650, 900):
            with self.subTest(width=width):
                self.window.geometry(f"{width}x435")
                self.window.update()
                picker = self.view.range_picker
                if picker.winfo_ismapped():
                    self.assertEqual(picker.cget("values"), tuple(self.view.range_buttons))
                    picker.set(chart.DEFAULT_PERIOD)
                    picker.event_generate("<<ComboboxSelected>>")
                    self.assertEqual(self.view.full_range[1] - self.view.full_range[0], 10 * 3600)
                    buttons = [picker]
                else:
                    buttons = list(self.view.range_buttons.values())
                buttons.append(self.view.reset_button)
                buttons.append(self.view.scope_picker)
                for button in buttons:
                    self.assertTrue(button.winfo_ismapped())
                    relative_x = button.winfo_rootx() - self.window.winfo_rootx()
                    self.assertGreaterEqual(relative_x, 0)
                    self.assertLessEqual(relative_x + button.winfo_reqwidth(), width)
                    self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.view._draw()
                self.assertIsNotNone(self.view.plot_bounds)
                ticks = self.canvas.find_withtag("time-tick")
                self.assertTrue(ticks)
                self.assertTrue(all(self.canvas.bbox(tick)[3] <= self.canvas.winfo_height() for tick in ticks))

    def test_multiple_day_ranges_select_individual_rolling_windows(self):
        now = int(DecemberClock.current.timestamp())
        points = [dict(quote(4, 0, 80), bucket=now - days * chart.DAY_SECONDS) for days in range(1, 7)]
        self.rows[(4, "total")] = points
        for days in (2, 3, 4, 5):
            with self.subTest(days=days):
                period = f"近 {days} 天"
                self.view.range_buttons[period].invoke()
                self.assertIn(period, self.view.range_picker.cget("values"))
                self.assertEqual(self.view.full_range, (now - days * chart.DAY_SECONDS, now))
                self.assertEqual(len(self.view.series_data[4]), days)
                labels = [self.canvas.itemcget(item, "text") for item in self.canvas.find_withtag("time-tick")]
                self.assertTrue(labels)
                self.assertTrue(all(len(label) == 5 for label in labels))

    def test_rolling_period_shows_adjacent_dates_at_midnight(self):
        morning = DecemberClock.current.replace(day=4, hour=1, minute=20)
        with patch.object(DecemberClock, "current", morning):
            self.view.reload()
            dates = [self.canvas.itemcget(item, "text") for item in self.canvas.find_withtag("time-tick")]
            self.assertTrue(any(date.startswith("12-03 ") for date in dates))
            self.assertTrue(any(date.startswith("12-04 ") for date in dates))
            self.view.range_buttons[chart.TODAY_LABEL].invoke()
            self.assertEqual(chart._beijing_time(self.view.full_range[0]).hour, 0)
            self.assertFalse(self.view.times)

    def test_short_chart_reserves_plot_and_keeps_time_ticks_visible(self):
        self.window.geometry("620x315")
        self.window.update()
        morning = DecemberClock.current.replace(day=4, hour=1, minute=20)
        with patch.object(DecemberClock, "current", morning):
            self.view.reload(reset=True)
        self.assertTrue(self.view.short)
        left, top, right, bottom = self.view.plot_bounds
        self.assertGreaterEqual(bottom - top, 135)
        self.assertTrue(self.canvas.find_withtag("series-1"))
        for tick in self.canvas.find_withtag("time-tick"):
            x1, y1, x2, y2 = self.canvas.bbox(tick)
            self.assertLessEqual(x2, self.canvas.winfo_width())
            self.assertLessEqual(y2, self.canvas.winfo_height())
            self.assertGreaterEqual(x1, 0)
            self.assertGreaterEqual(y1, bottom)
        self.rows[(4, "hourly")] = [quote(4, 4, 13.45)]
        self.view.metric_buttons[chart.HOURLY_LABEL].invoke()
        self.window.update()
        card = self.view.readouts[4]
        self.assertEqual(self.view.summary[4][0].get(), "¥13.45")
        self.assertGreaterEqual(card.selector.winfo_width(), card.selector.winfo_reqwidth())
        self.window.geometry("1010x650")
        self.window.update()
        self.assertFalse(self.view.short)
        self.assertTrue(all(card.detail.winfo_ismapped() for card in self.view.readouts.values()))
        self.assertEqual(self.view.summary[4][0].get(), "¥13.45/小时")

    def test_long_view_keeps_extrema_and_two_series(self):
        days = 14 * 24 * 60
        for tier in chart.SERIES:
            self.rows[(tier, "total")] = [quote(tier, minute, 99 if minute == -90 else 14 + tier)
                                         for minute in range(-days + 20, 10, 2)]
        self.view.period.set(chart.HISTORY_LABEL)
        self.view.reload()
        self.assertGreater(len(self.view.visible_times), 10000)
        for tier in chart.SERIES:
            line = self.canvas.find_withtag(f"series-{tier}")[0]
            coordinates = self.canvas.coords(line)
            self.assertLess(len(coordinates), 2 * len(self.view.visible_times))
            self.assertAlmostEqual(min(coordinates[1::2]), self.view._y(99))
            self.assertEqual(len(self.canvas.find_withtag(f"point-{tier}")), 1)


if __name__ == "__main__":
    unittest.main()
