"""Compare first-, second- and third-car minima on a shared time axis."""

from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
from math import ceil, floor, hypot, isfinite, log10
import tkinter as tk
from tkinter import font, ttk

from market_metrics import LEGACY_BUCKET_SECONDS


BEIJING = timezone(timedelta(hours=8))
MIN_VIEW_SECONDS = 12 * 60
DAY_SECONDS = 24 * 60 * 60
BEIJING_OFFSET = 8 * 60 * 60
TIME_STEPS = (120, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600,
              43200, DAY_SECONDS, 2 * DAY_SECONDS, 3 * DAY_SECONDS, 7 * DAY_SECONDS)
TOTAL_LABEL = "总价"
HOURLY_LABEL = "每小时估价"
TODAY_LABEL = "当天"
HISTORY_LABEL = "近 14 天"
DEFAULT_PERIOD = "近 10 小时"
PERIODS = (
    ("近 1 小时", "1小时", 3600),
    ("近 3 小时", "3小时", 3 * 3600),
    ("近 6 小时", "6小时", 6 * 3600),
    (DEFAULT_PERIOD, "10小时", 10 * 3600),
    ("近 24 小时", "24小时", DAY_SECONDS),
    (TODAY_LABEL, "当天", None),
    ("近 7 天", "7天", 7 * DAY_SECONDS),
    (HISTORY_LABEL, "14天", 14 * DAY_SECONDS),
)
PENDING_LABEL = "到期待核"
BACKGROUND = "#F7F7F2"
SURFACE = "#FFFFFF"
TEXT = "#202824"
MUTED = "#586760"
QUIET = "#EEF2EB"
BORDER = "#DCE3D9"
GRID = "#E8EDE6"
AXIS = "#C5CEC3"
ACCENT = "#285A45"
TARGET_STROKE = "#739780"
SELECTED = "#E2EDE2"
SERIES = {
    1: {"label": "头车", "ink": "#28639C"},
    2: {"label": "二车", "ink": "#AE522D"},
    3: {"label": "三车", "ink": "#7445A0"},
}


def _beijing_time(timestamp):
    return datetime.fromtimestamp(timestamp, tz=BEIJING)


def _period_bounds(period, now):
    timestamp = now.timestamp()
    durations = {label: seconds for label, _, seconds in PERIODS}
    duration = durations.get(period, durations[DEFAULT_PERIOD])
    if duration is None:
        midnight = datetime.combine(now.date(), time.min, tzinfo=BEIJING).timestamp()
        return midnight, max(midnight + MIN_VIEW_SECONDS, timestamp)
    return timestamp - duration, timestamp


def _price_ticks(prices, count):
    minimum, maximum = min(prices), max(prices)
    spread = maximum - minimum
    padding = spread * .08 if spread else max(.03, abs(minimum) * .07)
    low, high = max(0, minimum - padding), maximum + padding
    guess = max(.01, (high - low) / count)
    magnitude = 10 ** floor(log10(guess))
    step = next(multiplier * magnitude for multiplier in (1, 2, 2.5, 5, 10)
                if multiplier * magnitude >= guess)
    start, end = floor(low / step), ceil(high / step)
    return [index * step for index in range(start, end + 1)]


def _compress_segment(coordinates, pixel_width):
    """Keep each screen interval's endpoints and extremes in time order."""
    compact = []
    for _, points in groupby(coordinates, key=lambda point: int(point[0] / pixel_width)):
        interval = list(points)
        if len(interval) <= 4:
            compact.extend(interval)
            continue
        indices = range(len(interval))
        highest = min(indices, key=lambda index: interval[index][1])
        lowest = max(indices, key=lambda index: interval[index][1])
        compact.extend(interval[index] for index in sorted({0, highest, lowest, len(interval) - 1}))
    return compact


def _observations(rows, start, end):
    result = {}
    for row in rows:
        try:
            bucket, price = int(row["bucket"]), float(row["value"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if start <= bucket <= end and isfinite(price) and 0 <= price <= 1_000_000_000:
            result[bucket] = (bucket, price, row)
    return result


def _continuous(points):
    segment = []
    for point in points:
        if segment and not _adjacent(segment[-1], point):
            yield segment
            segment = []
        segment.append(point)
    if segment:
        yield segment


def _shared_tracks(segments_by_tier):
    """Combine exactly coincident edges into paths for a multicolor stroke."""
    edges = {}
    for tier, segments in segments_by_tier.items():
        for segment in segments:
            for start, end in zip(segment, segment[1:]):
                edges.setdefault((start[:2], end[:2]), []).append(tier)
    shared = sorted((edge, tuple(tiers)) for edge, tiers in edges.items() if len(tiers) > 1)
    tracks, tails = [], {}
    for (start, end), tiers in shared:
        points = tails.pop((tiers, start), None)
        if points is None:
            points = [start]
            tracks.append((tiers, points))
        points.append(end)
        tails[tiers, end] = points
    return tracks


def _adjacent(previous, point):
    width = point[2].get("cadence_seconds") or LEGACY_BUCKET_SECONDS
    previous_width = previous[2].get("cadence_seconds") or LEGACY_BUCKET_SECONDS
    start = point[0] // width * width
    previous_end = (previous[0] // previous_width + 1) * previous_width
    return start == previous_end


def _row_time(point):
    bucket, _, row = point
    try:
        timestamp = datetime.fromisoformat(row.get("checked_at", ""))
    except (ValueError, TypeError):
        return _beijing_time(bucket)
    return timestamp.astimezone(BEIJING) if timestamp.tzinfo else timestamp.replace(tzinfo=BEIJING)


def _pending(point):
    return point[2].get("qualifier") == PENDING_LABEL


class TrendView(ttk.Frame):
    def __init__(self, parent, query, px, open_url, show_quotes=None):
        super().__init__(parent, style="Trend.TFrame", padding=(px(12), px(9), px(12), px(8)))
        self.query = query
        self.px = px
        self.open_url = open_url
        self.show_quotes = show_quotes
        self.axis_font = font.nametofont("TkDefaultFont")
        self.heading_font = self.axis_font.copy()
        self.heading_font.configure(weight="bold")
        self.detail_font = self.axis_font.copy()
        self.detail_font.configure(size=9)
        self.tick_font = self.detail_font.copy()
        self.tick_font.configure(family="Segoe UI")
        self.chart_font = self.heading_font.copy()
        self.chart_font.configure(size=23)
        self.value_font = self.heading_font.copy()
        self.value_font.configure(family="Segoe UI Semibold", size=17)
        self.metric = tk.StringVar(self, value=TOTAL_LABEL)
        self.period = tk.StringVar(self, value=DEFAULT_PERIOD)
        self.date_range = tk.StringVar(self)
        self.caption = tk.StringVar(self)
        self.summary = {}
        self.readouts = []
        self.full_range = (0, 0)
        self.visible_range = (0, 0)
        self.plot_bounds = None
        self.price_range = None
        self._alert_target = None
        self.drag_from = None
        self.resize_job = None
        self.point_menu = None
        self.selection = None
        self.hover_bucket = None
        self.compact = False
        self.short = False
        self.errors = set()
        self.series_data = {tier: {} for tier in SERIES}
        self.times = []
        self.visible_times = []

        self._chart_styles()
        self._build_heading()
        panel = tk.Frame(self, background=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        panel.pack(fill="both", expand=True)
        self._build_chart_controls(panel)
        self._build_readouts(panel)
        self.footer = tk.Frame(panel, background=SURFACE)
        self.footer.pack(side="bottom", fill="x", padx=px(16), pady=(0, px(6)))
        tk.Label(self.footer, textvariable=self.caption, font=self.detail_font,
                 background=SURFACE, foreground=MUTED).pack(side="left")
        self.canvas = tk.Canvas(panel, background=SURFACE, highlightthickness=0,
                                borderwidth=0, height=px(160))
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._schedule_draw)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", self._clear_hover)
        self.canvas.bind("<ButtonPress-1>", self._start_pan)
        self.canvas.bind("<B1-Motion>", self._pan)
        self.canvas.bind("<ButtonRelease-1>", self._stop_pan)
        self.canvas.bind("<Double-Button-1>", self._open_point)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-4>", self._wheel)
        self.canvas.bind("<Button-5>", self._wheel)
        self.bind("<Configure>", self._fit_height)
        self.bind("<Destroy>", self._cancel_resize)

    def _chart_styles(self):
        style = ttk.Style(self)
        style.configure("Trend.TFrame", background=BACKGROUND)
        style.configure("ChartFilter.TButton", width=-1, padding=(self.px(10), self.px(4)),
                        background=SURFACE, foreground=MUTED, bordercolor=SURFACE, font=self.detail_font,
                        lightcolor=SURFACE, darkcolor=SURFACE)
        style.map("ChartFilter.TButton", background=[("selected", SELECTED), ("active", QUIET)],
                  foreground=[("selected", ACCENT), ("active", TEXT)],
                  bordercolor=[("focus", ACCENT), ("selected", SELECTED)],
                  lightcolor=[("selected", SELECTED)], darkcolor=[("selected", SELECTED)])
        style.configure("ChartLink.TButton", width=-1, padding=(self.px(7), self.px(3)),
                        background=SURFACE, foreground=ACCENT, bordercolor=SURFACE, font=self.detail_font,
                        lightcolor=SURFACE, darkcolor=SURFACE)
        style.map("ChartLink.TButton", background=[("active", QUIET)],
                  foreground=[("disabled", "#819087"), ("active", TEXT)],
                  bordercolor=[("focus", ACCENT)])
        style.configure("ChartMetric.TButton", width=-1, padding=(self.px(11), self.px(5)),
                        background=QUIET, foreground=MUTED, bordercolor=QUIET,
                        lightcolor=QUIET, darkcolor=QUIET)
        style.map("ChartMetric.TButton", background=[("selected", ACCENT), ("active", SELECTED)],
                  foreground=[("selected", SURFACE), ("active", ACCENT)],
                  bordercolor=[("focus", TEXT), ("selected", ACCENT)],
                  lightcolor=[("selected", ACCENT)], darkcolor=[("selected", ACCENT)])
        for tier, series in SERIES.items():
            name = f"Tier{tier}.ChartLink.TButton"
            style.configure(name, foreground=series["ink"], padding=(self.px(3), self.px(2)),
                            font=self.heading_font)

    def _build_heading(self):
        px = self.px
        self.heading = tk.Frame(self, background=BACKGROUND)
        self.heading.pack(fill="x", pady=(0, px(10)))
        title = tk.Frame(self.heading, background=BACKGROUND)
        title.pack(side="left")
        tk.Label(title, text="最低价走势", font=self.chart_font, background=BACKGROUND,
                 foreground=TEXT, padx=0, pady=0).pack(anchor="w")
        self.date_label = tk.Label(title, textvariable=self.date_range, font=self.detail_font, background=BACKGROUND,
                                   foreground=MUTED, padx=0, pady=0)
        self.date_label.pack(anchor="w")
        metrics = tk.Frame(self.heading, background=QUIET, padx=px(3), pady=px(3))
        metrics.pack(side="right")
        self.metric_buttons = self._filters(metrics, self.metric,
                                            ((TOTAL_LABEL, TOTAL_LABEL), (HOURLY_LABEL, HOURLY_LABEL)),
                                            style="ChartMetric.TButton", spacing=0)

    def _build_chart_controls(self, panel):
        px = self.px
        controls = tk.Frame(panel, background=SURFACE)
        controls.pack(fill="x", padx=px(14), pady=(px(6), px(2)))
        controls.columnconfigure(0, weight=1)
        filters = tk.Frame(controls, background=SURFACE)
        filters.grid(row=0, column=0, sticky="w")
        self.range_buttons = self._filters(filters, self.period, ((label, short) for label, short, _ in PERIODS))
        self.range_picker = ttk.Combobox(controls, textvariable=self.period,
                                         values=tuple(self.range_buttons), state="readonly", width=10)
        self.range_picker.bind("<<ComboboxSelected>>", lambda _: self.reload(reset=True))
        zoom = tk.Frame(controls, background=SURFACE)
        zoom.grid(row=0, column=1, sticky="e")
        self.zoom_in_button = ttk.Button(zoom, text="放大", style="ChartLink.TButton", command=lambda: self._zoom(.5))
        self.zoom_out_button = ttk.Button(zoom, text="缩小", style="ChartLink.TButton", command=lambda: self._zoom(2))
        self.reset_button = ttk.Button(zoom, text="还原", style="ChartLink.TButton", command=self._reset)
        for button in (self.zoom_in_button, self.zoom_out_button, self.reset_button):
            button.pack(side="left")
        if self.show_quotes is not None:
            ttk.Button(zoom, text="全部报价 ↗", style="ChartLink.TButton",
                       command=self._show_quotes).pack(side="left", padx=(px(7), 0))

        def arrange(event):
            use_picker = event.width < filters.winfo_reqwidth() + zoom.winfo_reqwidth() + px(8)
            if use_picker and filters.winfo_manager():
                filters.grid_remove()
                self.range_picker.grid(row=0, column=0, sticky="w")
            elif not use_picker and self.range_picker.winfo_manager():
                self.range_picker.grid_remove()
                filters.grid()

        controls.bind("<Configure>", arrange)

    def _fit_height(self, event):
        px = self.px
        compact = event.height < px(475)
        short = event.height < px(355)
        if (compact, short) == (self.compact, self.short):
            return
        self.compact, self.short = compact, short
        if short:
            title_size, heading_gap, readout_padding = 15, 4, 3
        elif compact:
            title_size, heading_gap, readout_padding = 17, 7, 5
        else:
            title_size, heading_gap, readout_padding = 23, 10, 7
        padding = (9, 5, 9, 4) if short else (12, 9, 12, 8)
        self.configure(padding=tuple(map(px, padding)))
        self.heading.pack_configure(pady=(0, px(heading_gap)))
        self.chart_font.configure(size=title_size)
        self.value_font.configure(size=13 if compact else 17)
        for content, detail in self.readouts:
            content.configure(pady=px(readout_padding))
            if short:
                detail.grid_remove()
            else:
                detail.grid()
        if compact:
            self.date_label.pack_forget()
            self.footer.pack_forget()
        else:
            self.date_label.pack(anchor="w")
            self.footer.pack(before=self.canvas, side="bottom", fill="x",
                             padx=px(16), pady=(0, px(6)))
        self._schedule_draw(event)

    def _filters(self, parent, variable, choices, *, style="ChartFilter.TButton", spacing=2):
        def choose(value):
            variable.set(value)
            self.reload(reset=True)

        buttons = {}
        for value, text in choices:
            button = ttk.Button(parent, text=text, style=style,
                                command=lambda selected=value: choose(selected))
            button.pack(side="left", padx=(0, self.px(spacing)))
            buttons[value] = button
        return buttons

    def _build_readouts(self, panel):
        px = self.px
        strip = tk.Frame(panel, background=SURFACE, padx=px(5))
        strip.pack(side="bottom", fill="x", padx=px(16), pady=(0, px(3)))
        tk.Frame(strip, background=BORDER, height=1).grid(row=0, column=0, columnspan=5, sticky="ew")
        for index, tier in enumerate(SERIES):
            column = index * 2
            strip.columnconfigure(column, weight=1, uniform="tier")
            self._build_summary(strip, column, tier)
            if index < len(SERIES) - 1:
                tk.Frame(strip, background=BORDER, width=1).grid(row=1, column=column + 1, sticky="ns",
                                                                pady=px(6))

    def _build_summary(self, strip, column, tier):
        px, style = self.px, SERIES[tier]
        content = tk.Frame(strip, background=SURFACE, padx=px(7), pady=px(7))
        content.grid(row=1, column=column, sticky="ew")
        content.columnconfigure(1, weight=1)
        glyph = tk.Canvas(content, width=px(12), height=px(14), borderwidth=0, highlightthickness=0,
                          background=SURFACE)
        glyph.grid(row=0, column=0, sticky="w", padx=(0, px(4)))
        self._marker(glyph, tier, px(6), px(7), False)
        if self.show_quotes is None:
            label = tk.Label(content, text=style["label"], font=self.heading_font, background=SURFACE,
                             foreground=style["ink"], padx=0, pady=0)
        else:
            label = ttk.Button(content, text=f"{style['label']} ↗", style=f"Tier{tier}.ChartLink.TButton",
                               command=lambda: self._show_quotes(tier))
        label.grid(row=0, column=1, sticky="w")
        value, detail = tk.StringVar(content), tk.StringVar(content)
        tk.Label(content, textvariable=value, font=self.value_font, background=SURFACE,
                 foreground=TEXT, padx=0, pady=0).grid(row=0, column=2, sticky="e")
        detail_label = tk.Label(content, textvariable=detail, font=self.detail_font,
                                background=SURFACE, foreground=MUTED, padx=0, pady=0)
        detail_label.grid(row=1, column=1, columnspan=2, sticky="w")
        self.readouts.append((content, detail_label))
        self.summary[tier] = (value, detail)

    def _metric(self):
        return "hourly" if self.metric.get() == HOURLY_LABEL else "total"

    def _amount(self, value):
        unit = "/小时" if self._metric() == "hourly" else ""
        return f"¥{value:,.2f}{unit}"

    def _show_quotes(self, tier=None):
        self.show_quotes(tier, self._metric())

    def set_alert_target(self, value=None):
        """Refresh the guide using the saved total-price threshold, or hide it."""
        target = None if value is None else float(value)
        if target != self._alert_target:
            self._alert_target = target
            self._draw()

    def reload(self, reset=False):
        metric = self._metric()
        now = datetime.now(BEIJING)
        period = self.period.get()
        start, end = _period_bounds(period, now)
        observation_end = min(end, now.timestamp())
        selection = (metric, period, now.date() if period == TODAY_LABEL else None)
        old_view, old_selection = self.visible_range, self.selection
        unzoomed = self.visible_range == self.full_range

        self.errors.clear()
        for tier in SERIES:
            try:
                self.series_data[tier] = _observations(self.query(tier, metric), start, observation_end)
            except Exception:
                self.series_data[tier] = {}
                self.errors.add(tier)
            self._update_summary(tier, now)
        self.times = sorted(set().union(*self.series_data.values()))
        self.full_range = (start, end)
        self.selection = selection
        if reset or unzoomed or selection != old_selection:
            self.visible_range = self.full_range
        else:
            self.visible_range = self._bounded(*old_view)
        for variable, buttons in ((self.metric, self.metric_buttons), (self.period, self.range_buttons)):
            for value, button in buttons.items():
                button.state(["selected" if value == variable.get() else "!selected"])
        self._draw()

    def _update_summary(self, tier, now):
        value, detail = self.summary[tier]
        observations = self.series_data[tier]
        if not observations:
            value.set("—")
            detail.set("趋势记录读取失败" if tier in self.errors else "所选时段暂无采样")
            return
        point = observations[max(observations)]
        sampled = _row_time(point)
        recorded = sampled.strftime("%H:%M" if sampled.date() == now.date() else "%m-%d %H:%M")
        status = f" · {PENDING_LABEL}" if _pending(point) else ""
        value.set(self._amount(point[1]))
        detail.set(f"最近 {recorded}{status}")

    def _schedule_draw(self, _):
        self._cancel_resize()
        self.resize_job = self.after(35, self._paint_scheduled)

    def _cancel_resize(self, _=None):
        if self.resize_job is not None:
            self.after_cancel(self.resize_job)
            self.resize_job = None

    def _paint_scheduled(self):
        self.resize_job = None
        self._draw()

    def _draw(self):
        canvas = self.canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        canvas.delete("all")
        self.hover_bucket = None
        self.plot_bounds = None
        if self.selection is None or width < self.px(240) or height < self.px(69):
            return
        start, end = self.visible_range
        start_date, end_date = _beijing_time(start), _beijing_time(end)
        end_label = end_date.strftime("%H:%M" if end_date.date() == start_date.date() else "%m/%d %H:%M")
        self.date_range.set(f"{start_date:%m/%d %H:%M}  —  {end_label}")
        self.visible_times = self.times[bisect_left(self.times, start):bisect_right(self.times, end)]
        visible = {tier: [points[bucket] for bucket in self.visible_times if bucket in points]
                   for tier, points in self.series_data.items()}
        prices = [point[1] for points in visible.values() for point in points]
        pending = any(_pending(point) for points in visible.values() for point in points)
        top = self.px(20 if self.compact else 23)
        right = width - self.px(28)
        bottom = height - self.tick_font.metrics("linespace") - self.px(11)
        tick_spacing = max(self.px(26), self.tick_font.metrics("linespace") + self.px(7))
        interval_count = max(1, min(6, (bottom - top) // tick_spacing))
        ticks = _price_ticks(prices, interval_count) if prices else []
        ylabels = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in ticks]
        label_width = max((self.tick_font.measure(label) for label in ylabels), default=0)
        left = max(self.px(48), label_width + self.px(24))
        self.plot_bounds = (left, top, right, bottom)
        self.price_range = (ticks[0], ticks[-1]) if ticks else (0, 1)
        canvas.create_text(self.px(17), self.px(9), anchor="w", fill=MUTED,
                           font=self.detail_font, text="元 / 小时" if self._metric() == "hourly" else "元")
        legend = f"○  {PENDING_LABEL}" if pending else ""
        if self.compact:
            legend = "  ·  ".join(filter(None, ("北京时间", legend)))
        canvas.create_text(right, self.px(9), anchor="e", fill=MUTED, font=self.detail_font,
                           text=legend, tags=("qualifier-legend",) if pending else ())
        for price, label in zip(ticks, ylabels):
            y = self._y(price)
            canvas.create_line(left, y, right, y, fill=GRID)
            canvas.create_text(left - self.px(11), y, anchor="e", fill=MUTED,
                               font=self.tick_font, text=label, tags=("price-tick",))
        canvas.create_line(left, bottom, right, bottom, fill=AXIS)
        self._draw_time_axis()
        if prices:
            self._draw_alert_target()
            self._draw_series(visible)
        else:
            x, y = (left + right) / 2, (top + bottom) / 2
            message = "所选时段暂无最低价记录" if not self.errors else "趋势记录暂不可读"
            canvas.create_text(x, y - self.px(9), text=message, justify="center", fill=TEXT,
                               font=self.heading_font, width=right - left - self.px(20))
            if self.selection[1] != HISTORY_LABEL and not self.errors and bottom - top >= self.px(55):
                canvas.create_text(x, y + self.px(13), text="切换到 14 天可查看更早的记录",
                                   fill=MUTED, font=self.detail_font)
        caption = "北京时间"
        if prices:
            caption += "  ·  滚轮缩放  ·  双击打开商品"
            if width >= self.px(630):
                caption = "北京时间  ·  滚轮缩放  ·  拖动平移  ·  双击数据点打开商品"
        self.caption.set(caption)
        view_width = end - start
        full_width = self.full_range[1] - self.full_range[0]
        self.zoom_in_button.configure(state="normal" if view_width > MIN_VIEW_SECONDS else "disabled")
        self.zoom_out_button.configure(state="normal" if view_width < full_width else "disabled")
        self.reset_button.configure(state="normal" if self.visible_range != self.full_range else "disabled")

    def _draw_alert_target(self):
        target = self._alert_target
        low, high = self.price_range
        if self._metric() != "total" or target is None or not low <= target <= high:
            return
        canvas, px = self.canvas, self.px
        left, top, right, _ = self.plot_bounds
        y = self._y(target)
        canvas.create_line(left, y, right, y, fill=TARGET_STROKE, dash=(px(4), px(4)),
                           width=px(1), tags=("alert-target",))
        gap = px(3)
        below = y - top < self.detail_font.metrics("linespace") + gap
        label_y = y + gap if below else y - gap
        canvas.create_text(right - px(4), label_y, anchor="ne" if below else "se", fill=ACCENT,
                           font=self.detail_font, text=f"目标 ¥{target:,.2f}", tags=("alert-target-label",))

    def _draw_time_axis(self):
        left, _, right, bottom = self.plot_bounds
        start, end = self.visible_range
        count = max(2, (right - left) // self.px(105))
        minimum_step = (end - start) / count
        step = next((size for size in TIME_STEPS if size >= minimum_step), TIME_STEPS[-1])
        first = ceil((start + BEIJING_OFFSET) / step) * step - BEIJING_OFFSET
        crosses_midnight = _beijing_time(start).date() != _beijing_time(end).date()
        if step >= DAY_SECONDS:
            pattern = "%m-%d"
        elif crosses_midnight:
            pattern = "%m-%d  %H:%M"
        else:
            pattern = "%H:%M"
        for stamp in range(first, floor(end) + 1, step):
            x = self._x(stamp)
            self.canvas.create_line(x, bottom, x, bottom + self.px(4), fill=AXIS)
            label = _beijing_time(stamp).strftime(pattern)
            inset = self.tick_font.measure(label) / 2 + self.px(3)
            label_x = max(inset, min(x, self.canvas.winfo_width() - inset))
            self.canvas.create_text(label_x, bottom + self.px(7), anchor="n", fill=MUTED,
                                    font=self.tick_font, text=label, tags=("time-tick",))

    def _draw_series(self, visible):
        markers = {}
        left, _, right, _ = self.plot_bounds
        segments_by_tier = {tier: list(_continuous(points)) for tier, points in visible.items()}
        for tier, points in visible.items():
            show_each = len(points) <= max(12, (right - left) / self.px(18))
            selected = []
            last_pending_x = -float("inf")
            for segment in segments_by_tier[tier]:
                if len(segment) > 1:
                    coordinates = self._screen_path(segment)
                    self._line(self.canvas, tier, coordinates, tags=("series", f"series-{tier}"))
                if show_each or len(segment) == 1:
                    selected.extend(segment)
                else:
                    for pending, group in groupby(segment, _pending):
                        if pending:
                            first = next(group)
                            x = self._x(first[0])
                            if x - last_pending_x >= self.px(88):
                                selected.append(first)
                                last_pending_x = x
            if points and not show_each and (not selected or selected[-1] != points[-1]):
                selected.append(points[-1])
            markers[tier] = selected
        for tiers, points in _shared_tracks(segments_by_tier):
            path = self._screen_path(points)
            for tier, outside in zip(tiers, reversed(range(len(tiers)))):
                self._line(self.canvas, tier, path, width=2 + 1.65 * outside, tags=("shared-series",))
        for tier, points in markers.items():
            occupied = set()
            pixel = self.px(3)
            for point in points:
                bucket, price, _ = point
                x, y = self._x(bucket), self._y(price)
                cell = (int(x / pixel), int(y / pixel), _pending(point))
                if cell in occupied:
                    continue
                occupied.add(cell)
                overlap = any(other_tier != tier and
                              (other := self.series_data[other_tier].get(bucket)) is not None and
                              other[1] == price for other_tier in SERIES)
                self._marker(self.canvas, tier, x, y, _pending(point),
                             nested=overlap, tags=("point", f"point-{tier}"))

    def _screen_path(self, points):
        coordinates = [(self._x(point[0]), self._y(point[1])) for point in points]
        if len(coordinates) > self.canvas.winfo_width():
            coordinates = _compress_segment(coordinates, self.px(3))
        return coordinates

    def _line(self, canvas, tier, coordinates, *, width=2, tags=()):
        canvas.create_line(*(number for point in coordinates for number in point), tags=tags,
                           fill=SERIES[tier]["ink"], width=self.px(width),
                           capstyle="round", joinstyle="round")

    def _marker(self, canvas, tier, x, y, pending, tags=(), *, hovered=False, nested=False, background=SURFACE):
        ink = SERIES[tier]["ink"]
        radius = self.px(5.5 if hovered else 4.5 if pending else 3.5)
        if nested:
            radius = self.px({1: 7.5, 2: 5.5, 3: 3.5}[tier])
        fill, outline = (background, ink) if pending else (ink, background)
        tags += ("pending",) if pending else ()
        paint = dict(fill=fill, outline=outline, width=self.px(1.65) if pending and not nested else 1, tags=tags)
        if tier == 1 or nested:
            canvas.create_oval(x - radius, y - radius, x + radius, y + radius, **paint)
        elif tier == 2:
            canvas.create_polygon(x, y - radius, x + radius, y, x, y + radius, x - radius, y, **paint)
        else:
            canvas.create_rectangle(x - radius, y - radius, x + radius, y + radius, **paint)

    def _x(self, timestamp):
        left, _, right, _ = self.plot_bounds
        start, end = self.visible_range
        return left + (timestamp - start) * (right - left) / (end - start)

    def _y(self, price):
        _, top, _, bottom = self.plot_bounds
        low, high = self.price_range
        return bottom - (price - low) * (bottom - top) / (high - low)

    def _bounded(self, start, end):
        low, high = self.full_range
        span = min(high - low, end - start)
        start = min(max(start, low), high - span)
        return (start, start + span)

    def _reset(self):
        self.visible_range = self.full_range
        self._draw()

    def _zoom(self, factor, pointer=None):
        if not self.plot_bounds:
            return
        start, end = self.visible_range
        left, _, right, _ = self.plot_bounds
        fraction = 1 if pointer is None else min(1, max(0, (pointer - left) / (right - left)))
        span = end - start
        minimum = MIN_VIEW_SECONDS
        width = min(self.full_range[1] - self.full_range[0], max(minimum, span * factor))
        new_start = start + (span - width) * fraction
        self.visible_range = self._bounded(new_start, new_start + width)
        self._draw()

    def _wheel(self, event):
        move_in = event.num == 4 or (event.num != 5 and event.delta > 0)
        self._zoom(.75 if move_in else 4 / 3, event.x)
        return "break"

    def _start_pan(self, event):
        if self.plot_bounds and self.visible_range != self.full_range:
            self.drag_from = (event.x, self.visible_range)

    def _pan(self, event):
        if not self.drag_from or not self.plot_bounds:
            return
        x, (start, end) = self.drag_from
        left, _, right, _ = self.plot_bounds
        offset = (x - event.x) * (end - start) / (right - left)
        self.visible_range = self._bounded(start + offset, end + offset)
        self._draw()

    def _stop_pan(self, _):
        self.drag_from = None

    def _near_bucket(self, x, y):
        if not self.plot_bounds or not self.visible_times:
            return None
        left, top, right, bottom = self.plot_bounds
        radius = self.px(16)
        if not (left - radius <= x <= right + radius and top - radius <= y <= bottom + radius):
            return None
        start, end = self.visible_range
        moment = start + (x - left) * (end - start) / (right - left)
        index = bisect_left(self.visible_times, moment)
        candidates = self.visible_times[max(index - 1, 0):index + 1]
        bucket = min(candidates, key=lambda value: abs(moment - value))
        return bucket if abs(self._x(bucket) - x) <= radius else None

    def _clear_hover(self, _=None):
        self.canvas.delete("hover")
        self.hover_bucket = None

    def _hover(self, event):
        if self.drag_from or (bucket := self._near_bucket(event.x, event.y)) is None:
            self._clear_hover()
            return
        if bucket == self.hover_bucket:
            return
        self._clear_hover()
        self.hover_bucket = bucket
        canvas, px = self.canvas, self.px
        pad = px(10)
        width = min(px(310), canvas.winfo_width() - pad * 4)
        compact = canvas.winfo_height() < px(225)
        x = self._x(bucket)
        _, top, _, bottom = self.plot_bounds
        canvas.create_line(x, top, x, bottom, fill="#87968B", dash=(3, 4), tags=("hover",))
        rows = [(_beijing_time(bucket).strftime("%m-%d %H:%M · 北京时间"), TEXT, self.heading_font, "hover-time")]
        for tier, style in SERIES.items():
            point = self.series_data[tier].get(bucket)
            if not point:
                rows.append((f"{style['label']}  ·  这段时间暂无记录", MUTED, self.axis_font, f"hover-tier-{tier}"))
                continue
            _, price, row = point
            status = f" · {PENDING_LABEL}" if _pending(point) else ""
            exact = _row_time(point).strftime("%H:%M:%S")
            rows.append((f"{style['label']}  {self._amount(price)}  ·  {exact}{status}",
                         style["ink"], self.heading_font, f"hover-tier-{tier}"))
            place = " · ".join(str(row[key]) for key in ("shop", "source") if row.get(key))
            title = " ".join(str(row.get("title") or "").split())
            if len(title) > 46:
                title = title[:45] + "…"
            if not compact and (place or title):
                detail = " · ".join(filter(None, (place, title)))
                rows.append((detail, MUTED, self.axis_font, "hover-offer"))
            self._marker(canvas, tier, x, self._y(price), _pending(point), tags=("hover",),
                         hovered=True, nested=any(other_tier != tier and
                                                  (other := self.series_data[other_tier].get(bucket)) is not None and
                                                  other[1] == price for other_tier in SERIES))
        first = None
        y = 0
        for label, color, typeface, tag in rows:
            item = canvas.create_text(0, y, text=label, fill=color, font=typeface,
                                      anchor="nw", width=width, tags=("tooltip", "hover", tag))
            first = first or item
            y = canvas.bbox(item)[3] + px(4)
        left, top, right, bottom = canvas.bbox("tooltip")
        shadow = canvas.create_rectangle(left - pad + px(2), top - pad + px(3),
                                         right + pad + px(2), bottom + pad + px(3),
                                         fill=GRID, width=0, tags=("tooltip", "hover"))
        box = canvas.create_rectangle(left - pad, top - pad, right + pad, bottom + pad,
                                      fill=SURFACE, outline=BORDER, tags=("tooltip", "hover"))
        canvas.tag_lower(shadow, first)
        canvas.tag_lower(box, first)
        dx = x + px(18)
        if dx + right + 2 * pad > canvas.winfo_width():
            dx = max(2 * pad, x - right - 2 * pad)
        dy = max(2 * pad, min(self.plot_bounds[1] + px(11), canvas.winfo_height() - bottom - 2 * pad))
        canvas.move("tooltip", dx, dy)

    def _open_point(self, event):
        if not self.plot_bounds or not self.visible_times:
            return
        left, top, right, bottom = self.plot_bounds
        radius = self.px(14)
        if not (left - radius <= event.x <= right + radius and top - radius <= event.y <= bottom + radius):
            return
        start, end = self.visible_range
        scale = (end - start) / (right - left)
        moment = start + (event.x - left) * scale
        begin = bisect_left(self.visible_times, moment - radius * scale)
        stop = bisect_right(self.visible_times, moment + radius * scale)
        nearby = []
        for bucket in self.visible_times[begin:stop]:
            for tier, points in self.series_data.items():
                point = points.get(bucket)
                if point and point[2].get("url"):
                    distance = hypot(event.x - self._x(bucket), event.y - self._y(point[1]))
                    if distance <= radius:
                        nearby.append((distance, bucket, tier, point))
        if not nearby:
            return
        nearby.sort()
        distance, bucket, _, point = nearby[0]
        same_moment = [item for item in nearby if item[1] == bucket and item[0] - distance <= self.px(4)]
        if len(same_moment) == 1:
            self.open_url(point[2]["url"])
            return
        if self.point_menu is None:
            self.point_menu = tk.Menu(self, tearoff=False)
        else:
            self.point_menu.delete(0, "end")
        menu = self.point_menu
        for _, _, tier, point in same_moment:
            menu.add_command(label=f"打开{SERIES[tier]['label']}商品 · {self._amount(point[1])}",
                             command=lambda url=point[2]["url"]: self.open_url(url))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
