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
SURFACE = "#FFFFFF"
TEXT = "#172334"
MUTED = "#5C6F82"
QUIET = "#F7F9FC"
BORDER = "#DDE4EC"
GRID = "#E7ECF2"
AXIS = "#CBD5E1"
ACCENT = "#0F766E"
ACCENT_DARK = "#115E59"
SERIES = {
    1: {"label": "头车", "ink": "#C65D2A", "tint": "#FFF4EB"},
    2: {"label": "二车", "ink": "#0F766E", "tint": "#EEF9F5"},
    3: {"label": "三车", "ink": "#7351BE", "tint": "#F5F1FC"},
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
    padding = spread * .15 if spread else max(.03, abs(minimum) * .07)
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


def _fit_line(text, typeface, width):
    if typeface.measure(text) <= width:
        return text
    end = len(text)
    while end and typeface.measure(text[:end] + "…") > width:
        end -= 1
    return text[:end] + "…"


class TrendView(ttk.Frame):
    def __init__(self, parent, query, px, open_url, show_quotes=None):
        super().__init__(parent, padding=(px(12), px(12), px(12), 0))
        self.query = query
        self.px = px
        self.open_url = open_url
        self.show_quotes = show_quotes
        self.axis_font = font.nametofont("TkDefaultFont")
        self.heading_font = self.axis_font.copy()
        self.heading_font.configure(weight="bold")
        self.detail_font = self.axis_font.copy()
        self.detail_font.configure(size=9)
        self.chart_font = self.heading_font.copy()
        self.chart_font.configure(size=13)
        self.value_font = self.heading_font.copy()
        self.value_font.configure(size=20)
        self.metric = tk.StringVar(self, value=TOTAL_LABEL)
        self.period = tk.StringVar(self, value=DEFAULT_PERIOD)
        self.chart_title = tk.StringVar(self)
        self.caption = tk.StringVar(self)
        self.summary = {}
        self.full_range = (0, 0)
        self.visible_range = (0, 0)
        self.plot_bounds = None
        self.price_range = None
        self.drag_from = None
        self.resize_job = None
        self.point_menu = None
        self.selection = None
        self.hover_bucket = None
        self.errors = set()
        self.series_data = {tier: {} for tier in SERIES}
        self.times = []
        self.visible_times = []

        self._chart_styles()
        cards = ttk.Frame(self)
        cards.pack(fill="x", pady=(0, px(12)))
        for column in range(len(SERIES)):
            cards.columnconfigure(column, weight=1, uniform="tier")
        for column, tier in enumerate(SERIES):
            self._build_summary(cards, column, tier)

        panel = tk.Frame(self, background=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        panel.pack(fill="both", expand=True)
        self._build_chart_controls(panel)
        tk.Label(panel, textvariable=self.caption, background=SURFACE, foreground=MUTED).pack(
            side="bottom", anchor="w", padx=px(15), pady=(0, px(6)))
        self.canvas = tk.Canvas(panel, background=SURFACE, highlightthickness=0,
                                borderwidth=0, height=px(150))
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
        self.bind("<Destroy>", self._cancel_resize)

    def _chart_styles(self):
        style = ttk.Style(self)
        style.configure("ChartFilter.TButton", width=-1, padding=(self.px(8), self.px(4)),
                        background=QUIET, foreground=MUTED, bordercolor=QUIET,
                        lightcolor=QUIET, darkcolor=QUIET)
        style.map("ChartFilter.TButton", background=[("selected", ACCENT_DARK), ("active", "#E8F2F3")],
                  foreground=[("selected", SURFACE), ("active", ACCENT_DARK)],
                  bordercolor=[("focus", ACCENT)], lightcolor=[("selected", ACCENT_DARK)],
                  darkcolor=[("selected", ACCENT_DARK)])
        style.configure("ChartLink.TButton", width=-1, padding=(self.px(7), self.px(3)),
                        background=SURFACE, foreground=ACCENT_DARK, bordercolor=SURFACE,
                        lightcolor=SURFACE, darkcolor=SURFACE)

    def _build_chart_controls(self, panel):
        px = self.px
        heading = tk.Frame(panel, background=SURFACE)
        heading.pack(fill="x", padx=px(14), pady=(px(7), px(5)))
        tk.Label(heading, textvariable=self.chart_title, font=self.chart_font,
                 background=SURFACE, foreground=TEXT).pack(side="left")
        if self.show_quotes is not None:
            ttk.Button(heading, text="查看报价 →", style="ChartLink.TButton",
                       command=self._show_quotes).pack(side="right", padx=(px(8), 0))
        metrics = tk.Frame(heading, background=SURFACE)
        metrics.pack(side="right")
        self.metric_buttons = self._filters(metrics, self.metric,
                                            ((TOTAL_LABEL, TOTAL_LABEL), (HOURLY_LABEL, HOURLY_LABEL)))

        controls = tk.Frame(panel, background=SURFACE)
        controls.pack(fill="x", padx=px(14), pady=(0, px(3)))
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
        self.reset_button = ttk.Button(zoom, text="恢复范围", style="ChartLink.TButton", command=self._reset)
        for button in (self.zoom_in_button, self.zoom_out_button, self.reset_button):
            button.pack(side="left")

        def arrange(event):
            use_picker = event.width < filters.winfo_reqwidth() + zoom.winfo_reqwidth() + px(8)
            if use_picker and filters.winfo_manager():
                filters.grid_remove()
                self.range_picker.grid(row=0, column=0, sticky="w")
            elif not use_picker and self.range_picker.winfo_manager():
                self.range_picker.grid_remove()
                filters.grid()

        controls.bind("<Configure>", arrange)

    def _filters(self, parent, variable, choices):
        def choose(value):
            variable.set(value)
            self.reload(reset=True)

        buttons = {}
        for value, text in choices:
            button = ttk.Button(parent, text=text, style="ChartFilter.TButton",
                                command=lambda selected=value: choose(selected))
            button.pack(side="left", padx=(0, self.px(3)))
            buttons[value] = button
        return buttons

    def _build_summary(self, cards, column, tier):
        px, style = self.px, SERIES[tier]
        ink, tint = style["ink"], style["tint"]
        card = tk.Frame(cards, background=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        card.grid(row=0, column=column, sticky="ew", padx=(0, px(9) if column < len(SERIES) - 1 else 0))
        tk.Frame(card, height=px(2), background=ink).pack(fill="x")
        content = tk.Frame(card, background=SURFACE, padx=px(10), pady=px(5))
        content.pack(fill="x")
        content.columnconfigure(1, weight=1)
        glyph = tk.Canvas(content, width=px(27), height=px(20), borderwidth=0, highlightthickness=0,
                          background=tint)
        glyph.grid(row=0, column=0, sticky="w", padx=(0, px(7)))
        self._line(glyph, tier, [(px(3), px(10)), (px(24), px(10))])
        self._marker(glyph, tier, px(14), px(10), False, background=tint)
        tk.Label(content, text=style["label"], font=self.heading_font, background=SURFACE,
                 foreground=TEXT).grid(row=0, column=1, sticky="w")
        if self.show_quotes is not None:
            ttk.Button(content, text="报价 →", style="ChartLink.TButton",
                       command=lambda: self._show_quotes(tier)).grid(row=0, column=2, sticky="e")
        value, detail = tk.StringVar(content), tk.StringVar(content)
        tk.Label(content, textvariable=value, font=self.value_font, background=SURFACE,
                 foreground=ink).grid(row=1, column=0, columnspan=3, sticky="w", pady=(px(1), 0))
        tk.Label(content, textvariable=detail, font=self.detail_font, background=SURFACE, foreground=MUTED).grid(
            row=2, column=0, columnspan=3, sticky="w")
        self.summary[tier] = (value, detail)

    def _metric(self):
        return "hourly" if self.metric.get() == HOURLY_LABEL else "total"

    def _amount(self, value):
        unit = "/小时" if self._metric() == "hourly" else ""
        return f"¥{value:,.2f}{unit}"

    def _show_quotes(self, tier=None):
        self.show_quotes(tier, self._metric())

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
        self.chart_title.set("最低每小时估价（元/小时）" if metric == "hourly" else "最低总价（元）")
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
        if width < self.px(240) or height < self.px(92) or self.selection is None:
            return
        start, end = self.visible_range
        self.visible_times = self.times[bisect_left(self.times, start):bisect_right(self.times, end)]
        visible = {tier: [points[bucket] for bucket in self.visible_times if bucket in points]
                   for tier, points in self.series_data.items()}
        prices = [point[1] for points in visible.values() for point in points]
        pending = any(_pending(point) for points in visible.values() for point in points)
        top = self.px(28 if pending else 16)
        right, bottom = width - self.px(31), height - self.px(36)
        tick_spacing = max(self.px(30), self.axis_font.metrics("linespace") + self.px(10))
        interval_count = max(1, min(6, (bottom - top) // tick_spacing))
        ticks = _price_ticks(prices, interval_count) if prices else []
        ylabels = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in ticks]
        label_width = max((self.axis_font.measure(label) for label in ylabels), default=0)
        left = max(self.px(58), label_width + self.px(19))
        self.plot_bounds = (left, top, right, bottom)
        self.price_range = (ticks[0], ticks[-1]) if ticks else (0, 1)
        if pending:
            x, y = right, self.px(14)
            canvas.create_text(x, y, anchor="e", fill=MUTED, font=self.axis_font,
                               text=f"○  {PENDING_LABEL}", tags=("qualifier-legend",))
        self._draw_time_axis()
        for price, label in zip(ticks, ylabels):
            y = self._y(price)
            canvas.create_line(left, y, right, y, fill=GRID)
            canvas.create_text(left - self.px(9), y, anchor="e", fill=MUTED,
                               font=self.axis_font, text=label, tags=("price-tick",))
        canvas.create_line(left, bottom, right, bottom, fill=AXIS)
        if prices:
            self._draw_series(visible)
        else:
            x, y = (left + right) / 2, (top + bottom) / 2
            message = "所选时段暂无最低价记录" if not self.errors else "趋势记录暂不可读"
            canvas.create_text(x, y - self.px(9), text=message, justify="center", fill=TEXT,
                               font=self.heading_font, width=right - left - self.px(20))
            if self.selection[1] != HISTORY_LABEL and not self.errors:
                canvas.create_text(x, y + self.px(13), text="切换到 14 天可查看更早的记录",
                                   fill=MUTED, font=self.axis_font)
        caption = "北京时间"
        if prices:
            caption += "  ·  滚轮缩放 / 拖动平移  ·  双击数据点打开商品"
        self.caption.set(caption)
        view_width = end - start
        full_width = self.full_range[1] - self.full_range[0]
        self.zoom_in_button.configure(state="normal" if view_width > MIN_VIEW_SECONDS else "disabled")
        self.zoom_out_button.configure(state="normal" if view_width < full_width else "disabled")
        self.reset_button.configure(state="normal" if self.visible_range != self.full_range else "disabled")

    def _draw_time_axis(self):
        left, top, right, bottom = self.plot_bounds
        start, end = self.visible_range
        count = max(2, (right - left) // self.px(105))
        minimum_step = (end - start) / count
        step = next((size for size in TIME_STEPS if size >= minimum_step), TIME_STEPS[-1])
        first = ceil((start + BEIJING_OFFSET) / step) * step - BEIJING_OFFSET
        crosses_midnight = _beijing_time(start).date() != _beijing_time(end).date()
        if step >= DAY_SECONDS:
            pattern = "%m-%d"
        elif crosses_midnight:
            pattern = "%m-%d\n%H:%M"
        else:
            pattern = "%H:%M"
        for stamp in range(first, floor(end) + 1, step):
            x = self._x(stamp)
            self.canvas.create_line(x, top, x, bottom, fill=QUIET)
            self.canvas.create_text(x, bottom + self.px(7), anchor="n", fill=MUTED, justify="center",
                                    font=self.axis_font, text=_beijing_time(stamp).strftime(pattern),
                                    tags=("time-tick",))

    def _draw_series(self, visible):
        markers = {}
        left, _, right, _ = self.plot_bounds
        for tier, points in visible.items():
            show_each = len(points) <= max(12, (right - left) / self.px(18))
            selected = []
            for segment in _continuous(points):
                if len(segment) > 1:
                    coordinates = [(self._x(point[0]), self._y(point[1])) for point in segment]
                    if len(coordinates) > self.canvas.winfo_width():
                        coordinates = _compress_segment(coordinates, self.px(3))
                    self._line(self.canvas, tier, coordinates, tags=("series", f"series-{tier}"))
                if show_each or len(segment) == 1:
                    selected.extend(segment)
                else:
                    for pending, group in groupby(segment, _pending):
                        if pending:
                            selected.append(next(group))
            if points and not show_each and (not selected or selected[-1] != points[-1]):
                selected.append(points[-1])
            markers[tier] = selected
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

    def _line(self, canvas, tier, coordinates, tags=()):
        paint = dict(fill=SERIES[tier]["ink"], width=self.px(3 if tier == 2 else 2), joinstyle="round")
        if tier == 1:
            paint["dash"] = (self.px(2), self.px(3))
        elif tier == 3:
            paint["dash"] = (self.px(6), self.px(3))
        canvas.create_line(*(number for point in coordinates for number in point), tags=tags, **paint)

    def _marker(self, canvas, tier, x, y, pending, tags=(), *, hovered=False, nested=False, background=SURFACE):
        ink = SERIES[tier]["ink"]
        radius = self.px(6 if hovered else 5 if pending else 4)
        if nested:
            # Draw coincident tiers as concentric markers. The outer rings
            # preserve each tier's color when three prices are identical.
            radius = self.px({1: 6, 2: 5, 3: 4}.get(tier, 4))
        fill, outline = (background, ink) if pending else (ink, background)
        tags += ("pending",) if pending else ()
        paint = dict(fill=fill, outline=outline, width=self.px(2) if pending and not nested else 1, tags=tags)
        if tier == 1:
            canvas.create_polygon(x, y - radius, x + radius, y + radius,
                                  x - radius, y + radius, **paint)
        elif tier == 2:
            canvas.create_oval(x - radius, y - radius, x + radius, y + radius, **paint)
        else:
            canvas.create_polygon(x, y - radius, x + radius, y, x, y + radius, x - radius, y, **paint)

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
        canvas.create_line(x, top, x, bottom, fill="#889AAF", dash=(3, 4), tags=("hover",))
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
            if place or title:
                detail = " · ".join(filter(None, (place, title)))
                if compact:
                    detail = _fit_line(detail, self.axis_font, width)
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
