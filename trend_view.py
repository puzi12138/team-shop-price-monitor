"""Compare Team and Plus price minima on a shared time axis."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
from math import ceil, floor, hypot, isfinite, log10
import tkinter as tk
from tkinter import font, ttk

from market_metrics import LEGACY_BUCKET_SECONDS, REFRESH_SECONDS, trend_bucket_width
from smooth_chart import paint_series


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
    ("近 2 天", "2天", 2 * DAY_SECONDS),
    ("近 3 天", "3天", 3 * DAY_SECONDS),
    ("近 4 天", "4天", 4 * DAY_SECONDS),
    ("近 5 天", "5天", 5 * DAY_SECONDS),
    ("近 7 天", "7天", 7 * DAY_SECONDS),
    (HISTORY_LABEL, "14天", 14 * DAY_SECONDS),
)
PENDING_LABEL = "到期待核"
NO_RECORD = "暂无记录"
BACKGROUND = "#F4F6FA"
SURFACE = "#FFFFFF"
TEXT = "#15253B"
MUTED = "#526279"
QUIET = "#EBF0F8"
BORDER = "#DDE4EE"
GRID = "#E9EEF5"
AXIS = "#C5D1E0"
ACCENT = "#284F9B"
SELECTED = "#E1EAFB"
SERIES = {
    1: {"label": "头车", "glyph": "●", "ink": "#2B5BC2", "tint": "#EDF3FC", "guide": "#91A9DC", "gap": "#6487D0"},
    2: {"label": "二车", "glyph": "◆", "ink": "#B25327", "tint": "#FBF2EC", "guide": "#C9A591", "gap": "#C48566"},
    3: {"label": "三车", "glyph": "■", "ink": "#7443A0", "tint": "#F5EFFA", "guide": "#B39ACB", "gap": "#9E79BB"},
    4: {"label": "Plus", "glyph": "▲", "ink": "#147C69", "tint": "#EAF7F4", "guide": "#89BEB4", "gap": "#579F92"},
}
ALL_CURVES = "全部曲线"
TEAM_CURVES = "Team 曲线"
CURVE_SCOPES = {ALL_CURVES: tuple(SERIES), TEAM_CURVES: (1, 2, 3)}
CURVE_SCOPES.update((series["label"], (tier,)) for tier, series in SERIES.items())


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


def _sample_window(point):
    cadence = point[2].get("cadence_seconds") or LEGACY_BUCKET_SECONDS
    width = trend_bucket_width(cadence)
    start = point[0] // width * width
    # A slower round can finish one bucket later without missing a scheduled scan.
    tolerance = width if cadence > REFRESH_SECONDS else 0
    return start, start + cadence, tolerance


def _adjacent(previous, point):
    # During a cadence change a legacy bin may overlap the next recording.
    _, expected_end, tolerance = _sample_window(previous)
    return _sample_window(point)[0] <= expected_end + tolerance


def _shared_gaps(visible):
    windows = {point[0]: _sample_window(point) for points in visible.values() for point in points}
    gaps = []
    expected_end = None
    tolerance = 0
    for _, (start, end, next_tolerance) in sorted(windows.items()):
        if expected_end is not None and start > expected_end + tolerance:
            gaps.append((expected_end, start))
        # After a cadence change the newer round sets the next expected window.
        expected_end, tolerance = end, next_tolerance
    return gaps


def _in_gap(gaps, timestamp):
    previous = bisect_right(gaps, (timestamp, float("inf"))) - 1
    return previous >= 0 and timestamp < gaps[previous][1]


def _row_time(point):
    bucket, _, row = point
    try:
        timestamp = datetime.fromisoformat(row.get("checked_at", ""))
    except (ValueError, TypeError):
        return _beijing_time(bucket)
    return timestamp.astimezone(BEIJING) if timestamp.tzinfo else timestamp.replace(tzinfo=BEIJING)


def _pending(point):
    return point[2].get("qualifier") == PENDING_LABEL


@dataclass
class _PriceCard:
    frame: tk.Frame
    swatch: tk.Frame
    content: tk.Frame
    selector: ttk.Button
    number: tk.Label
    detail: tk.Label
    quotes: ttk.Button | None


class TrendView(ttk.Frame):
    def __init__(self, parent, query, px, open_url, show_quotes=None, *, block_offer=None):
        super().__init__(parent, style="Trend.TFrame", padding=(px(12), px(9), px(12), px(8)))
        self.query = query
        self.px = px
        self.open_url = open_url
        self.show_quotes = show_quotes
        self.block_offer = block_offer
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
        self.value_font.configure(family="Segoe UI Semibold", size=21)
        self.metric = tk.StringVar(self, value=TOTAL_LABEL)
        self.period = tk.StringVar(self, value=DEFAULT_PERIOD)
        self.scope = tk.StringVar(self, value=ALL_CURVES)
        self.caption = tk.StringVar(self)
        self.summary = {}
        self.readouts = {}
        self.full_range = (0, 0)
        self.visible_range = (0, 0)
        self.plot_bounds = None
        self.price_range = None
        self._series_image = None
        self._alert_targets = {}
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
        self.shared_gaps = []
        self.series_gaps = {}

        self._chart_styles()
        self._build_heading()
        self._build_readouts()
        panel = tk.Frame(self, background=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        panel.pack(fill="both", expand=True)
        self._build_chart_controls(panel)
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
        if self.block_offer is not None:
            self.canvas.bind("<Button-3>", self._block_point)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-4>", self._wheel)
        self.canvas.bind("<Button-5>", self._wheel)
        self.bind("<Configure>", self._fit_height)
        self.bind("<Destroy>", self._cancel_resize)

    def _chart_styles(self):
        style = ttk.Style(self)
        style.configure("Trend.TFrame", background=BACKGROUND)
        style.configure("ChartFilter.TButton", width=-1, padding=(self.px(7), self.px(4)),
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
                  foreground=[("disabled", "#8795A9"), ("active", TEXT)],
                  bordercolor=[("focus", ACCENT)])
        style.configure("ChartMetric.TButton", width=-1, padding=(self.px(11), self.px(5)),
                        background=QUIET, foreground=MUTED, bordercolor=QUIET,
                        lightcolor=QUIET, darkcolor=QUIET)
        style.map("ChartMetric.TButton", background=[("selected", ACCENT), ("active", SELECTED)],
                  foreground=[("selected", SURFACE), ("active", ACCENT)],
                  bordercolor=[("focus", TEXT), ("selected", ACCENT)],
                  lightcolor=[("selected", ACCENT)], darkcolor=[("selected", ACCENT)])
        style.configure("Compact.ChartMetric.TButton", padding=(self.px(9), self.px(3)))
        for tier, series in SERIES.items():
            name = f"Tier{tier}.ChartCard.TButton"
            style.configure(name, width=-1, background=SURFACE, foreground=series["ink"],
                            bordercolor=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE,
                            font=self.heading_font, padding=(self.px(3), self.px(1)))
            style.map(name, background=[("selected", series["tint"]), ("active", QUIET)],
                      bordercolor=[("focus", series["ink"]), ("selected", series["tint"]),
                                   ("active", QUIET)],
                      lightcolor=[("selected", series["tint"])], darkcolor=[("selected", series["tint"])])
            style.configure(f"Compact.{name}", font=self.detail_font)

    def _build_heading(self):
        px = self.px
        self.heading = tk.Frame(self, background=BACKGROUND)
        self.heading.pack(fill="x", pady=(0, px(10)))
        tk.Label(self.heading, text="最低价走势", font=self.chart_font, background=BACKGROUND,
                 foreground=TEXT, padx=0, pady=0).pack(side="left")
        self.metric_bar = tk.Frame(self.heading, background=QUIET, padx=px(3), pady=px(3))
        self.metric_bar.pack(side="right")
        self.metric_buttons = self._filters(self.metric_bar, self.metric,
                                            ((TOTAL_LABEL, TOTAL_LABEL), (HOURLY_LABEL, HOURLY_LABEL)),
                                            style="ChartMetric.TButton", spacing=0)

    def _build_chart_controls(self, panel):
        px = self.px
        controls = tk.Frame(panel, background=SURFACE)
        controls.pack(fill="x", padx=px(13), pady=(px(8), px(5)))
        self.controls = controls
        controls.columnconfigure(1, weight=1)
        self.scope_picker = ttk.Combobox(controls, textvariable=self.scope,
                                         values=tuple(CURVE_SCOPES), state="readonly", width=9)
        self.scope_picker.grid(row=0, column=0, sticky="w", padx=(0, px(10)))
        self.scope_picker.bind("<<ComboboxSelected>>", self._apply_scope)
        filters = tk.Frame(controls, background=SURFACE)
        filters.grid(row=0, column=1, sticky="w")
        self.range_buttons = self._filters(filters, self.period, ((label, short) for label, short, _ in PERIODS),
                                           spacing=1)
        self.range_picker = ttk.Combobox(controls, textvariable=self.period,
                                         values=tuple(self.range_buttons), state="readonly", width=10)
        self.range_picker.bind("<<ComboboxSelected>>", lambda _: self.reload(reset=True))
        zoom = tk.Frame(controls, background=SURFACE)
        zoom.grid(row=0, column=2, sticky="e")
        self.zoom_in_button = ttk.Button(zoom, text="放大", style="ChartLink.TButton", command=lambda: self._zoom(.5))
        self.zoom_out_button = ttk.Button(zoom, text="缩小", style="ChartLink.TButton", command=lambda: self._zoom(2))
        self.reset_button = ttk.Button(zoom, text="还原", style="ChartLink.TButton", command=self._reset)
        for button in (self.zoom_in_button, self.zoom_out_button, self.reset_button):
            button.pack(side="left")
        if self.show_quotes is not None:
            ttk.Button(zoom, text="报价 ↗", style="ChartLink.TButton",
                       command=lambda: self._show_quotes()).pack(side="left", padx=(px(7), 0))

        def arrange(event):
            required = self.scope_picker.winfo_reqwidth() + filters.winfo_reqwidth() + zoom.winfo_reqwidth()
            use_picker = event.width < required + px(18)
            if use_picker and filters.winfo_manager():
                filters.grid_remove()
                self.range_picker.grid(row=0, column=1, sticky="w")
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
            title_size, heading_gap, readout_padding = 16, 4, 2
        elif compact:
            title_size, heading_gap, readout_padding = 19, 7, 4
        else:
            title_size, heading_gap, readout_padding = 23, 10, 6
        padding = (9, 5, 9, 4) if short else (12, 9, 12, 8)
        self.configure(padding=tuple(map(px, padding)))
        self.heading.pack_configure(pady=(0, px(heading_gap)))
        self.strip.pack_configure(pady=(0, px(6 if short else 10)))
        self.controls.pack_configure(pady=(px(5 if short else 8), px(2 if short else 5)))
        self.metric_bar.configure(pady=px(2 if short else 3))
        for button in self.metric_buttons.values():
            button.configure(style="Compact.ChartMetric.TButton" if short else "ChartMetric.TButton")
        self.chart_font.configure(size=title_size)
        self.value_font.configure(size=11 if short else 16 if compact else 21)
        for tier, card in self.readouts.items():
            card.content.configure(padx=px(6 if short else 9), pady=px(readout_padding))
            base = f"Tier{tier}.ChartCard.TButton"
            card.selector.configure(style=f"Compact.{base}" if short else base)
            if short:
                card.detail.grid_remove()
                if card.quotes is not None:
                    card.quotes.grid_remove()
                card.number.configure(anchor="e")
                card.number.grid_configure(row=0, column=1, columnspan=1)
            else:
                card.detail.grid()
                if card.quotes is not None:
                    card.quotes.grid()
                card.number.configure(anchor="w")
                card.number.grid_configure(row=1, column=0, columnspan=2)
        if compact:
            self.footer.pack_forget()
        else:
            self.footer.pack(before=self.canvas, side="bottom", fill="x",
                             padx=px(16), pady=(0, px(6)))
        now = datetime.now(BEIJING)
        for tier in SERIES:
            self._update_summary(tier, now)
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

    def _build_readouts(self):
        px = self.px
        self.strip = tk.Frame(self, background=BACKGROUND)
        self.strip.pack(fill="x", pady=(0, px(10)))
        for column, (tier, series) in enumerate(SERIES.items()):
            self.strip.columnconfigure(column, weight=1, uniform="tier")
            card = tk.Frame(self.strip, background=SURFACE, highlightbackground=BORDER, highlightthickness=1)
            card.grid(row=0, column=column, sticky="nsew", padx=(0, px(8) if column + 1 < len(SERIES) else 0))
            swatch = tk.Frame(card, background=series["ink"], height=px(3))
            swatch.pack(fill="x")
            content = tk.Frame(card, background=SURFACE, padx=px(9), pady=px(6))
            content.pack(fill="both", expand=True)
            content.columnconfigure(0, weight=1)
            selector = ttk.Button(content, text=f"{series['glyph']}  {series['label']}",
                                  style=f"Tier{tier}.ChartCard.TButton",
                                  command=lambda selected=tier: self._focus_curve(selected))
            selector.grid(row=0, column=0, sticky="w")
            quotes = None
            if self.show_quotes is not None:
                quotes = ttk.Button(content, text="↗", style="ChartLink.TButton",
                                    command=lambda selected=tier: self._show_quotes(selected))
                quotes.grid(row=0, column=1, sticky="e")
            value, detail = tk.StringVar(content), tk.StringVar(content)
            number = tk.Label(content, textvariable=value, font=self.value_font, background=SURFACE,
                              foreground=TEXT, anchor="w", padx=0, pady=0)
            number.grid(row=1, column=0, columnspan=2, sticky="ew")
            caption = tk.Label(content, textvariable=detail, font=self.detail_font, background=SURFACE,
                               foreground=MUTED, anchor="w", padx=0, pady=0)
            caption.grid(row=2, column=0, columnspan=2, sticky="ew")
            for part in (card, swatch, content, number, caption):
                part.configure(cursor="hand2")
                part.bind("<Button-1>", lambda _, selected=tier: self._focus_curve(selected))
            self.summary[tier] = (value, detail)
            self.readouts[tier] = _PriceCard(card, swatch, content, selector, number, caption, quotes)

    def _metric(self):
        return "hourly" if self.metric.get() == HOURLY_LABEL else "total"

    def _amount(self, value, *, show_unit=True):
        unit = "/小时" if show_unit and self._metric() == "hourly" else ""
        return f"¥{value:,.2f}{unit}"

    def _show_quotes(self, tier=None):
        active = self._active_tiers()
        if tier is None and len(active) == 1:
            tier = active[0]
        self.show_quotes(tier, self._metric())

    def _active_tiers(self):
        return CURVE_SCOPES[self.scope.get()]

    def _focus_curve(self, tier):
        label = SERIES[tier]["label"]
        self.scope.set(ALL_CURVES if self.scope.get() == label else label)
        self._apply_scope()

    def _apply_scope(self, _event=None):
        active = self._active_tiers()
        for tier, card in self.readouts.items():
            in_focus = active == (tier,)
            series = SERIES[tier]
            card.frame.configure(highlightbackground=series["ink"] if in_focus else BORDER)
            card.swatch.configure(background=series["ink"] if tier in active else BORDER)
            card.selector.state(["selected" if in_focus else "!selected"])
        self.times = sorted(set().union(*(self.series_data[tier] for tier in active)))
        self._draw()

    def set_alert_targets(self, values):
        """Display guides for enabled total-price rules that are in view."""
        targets = {tier: float(value) for tier, value in values.items() if tier in SERIES and value is not None}
        if targets != self._alert_targets:
            self._alert_targets = targets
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
        self.full_range = (start, end)
        self.selection = selection
        if reset or unzoomed or selection != old_selection:
            self.visible_range = self.full_range
        else:
            self.visible_range = self._bounded(*old_view)
        for variable, buttons in ((self.metric, self.metric_buttons), (self.period, self.range_buttons)):
            for value, button in buttons.items():
                button.state(["selected" if value == variable.get() else "!selected"])
        self._apply_scope()

    def _update_summary(self, tier, now):
        value, detail = self.summary[tier]
        observations = self.series_data[tier]
        self.readouts[tier].number.configure(foreground=TEXT if observations else MUTED)
        if not observations:
            if tier in self.errors:
                value.set("—")
                detail.set("趋势记录读取失败")
            else:
                value.set(NO_RECORD)
                detail.set("")
            return
        point = observations[max(observations)]
        sampled = _row_time(point)
        recorded = sampled.strftime("%H:%M" if sampled.date() == now.date() else "%m-%d %H:%M")
        status = f" · {PENDING_LABEL}" if _pending(point) else ""
        value.set(self._amount(point[1], show_unit=not self.short))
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
        self._series_image = None
        self.hover_bucket = None
        self.plot_bounds = None
        self.shared_gaps = []
        self.series_gaps = {}
        if self.selection is None or width < self.px(240) or height < self.px(69):
            return
        start, end = self.visible_range
        start_date, end_date = _beijing_time(start), _beijing_time(end)
        end_label = end_date.strftime("%H:%M" if end_date.date() == start_date.date() else "%m/%d %H:%M")
        self.visible_times = self.times[bisect_left(self.times, start):bisect_right(self.times, end)]
        active = self._active_tiers()
        visible = {tier: [self.series_data[tier][bucket] for bucket in self.visible_times
                          if bucket in self.series_data[tier]] for tier in active}
        prices = [point[1] for points in visible.values() for point in points]
        pending = any(_pending(point) for points in visible.values() for point in points)
        self.shared_gaps = _shared_gaps(visible)
        top = self.px(21 if self.short else 28)
        bottom = height - self.tick_font.metrics("linespace") - self.px(11)
        gap_label_space = self.detail_font.metrics("linespace") + self.px(3)
        gap_label_width = self.detail_font.measure(NO_RECORD) + self.px(18)
        if bottom - top < self.px(135) + gap_label_space or not any(
            (gap_end - gap_start) * (width - self.px(110)) >= (end - start) * gap_label_width
            for gap_start, gap_end in self.shared_gaps
        ):
            gap_label_space = 0
        top += gap_label_space
        tick_spacing = max(self.px(26), self.tick_font.metrics("linespace") + self.px(7))
        interval_count = max(1, min(6, (bottom - top) // tick_spacing))
        ticks = _price_ticks(prices, interval_count) if prices else []
        ylabels = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in ticks]
        label_width = max((self.tick_font.measure(label) for label in ylabels), default=0)
        left = max(self.px(48), label_width + self.px(24))
        self.price_range = (ticks[0], ticks[-1]) if ticks else (0, 1)
        guides = self._target_groups() if prices else []
        guide_width = max((self.detail_font.measure(label) for _, label, _, _ in guides), default=0)
        right_edge = width - self.px(16)
        label_room = guide_width + self.px(12) if guides else 0
        if right_edge - left - label_room < self.px(260):
            label_room = 0
        right = right_edge - label_room
        self.plot_bounds = (left, top, right, bottom)
        canvas.create_text(self.px(17), self.px(10), anchor="w", fill=MUTED,
                           font=self.detail_font, text="元 / 小时" if self._metric() == "hourly" else "元")
        period_label = f"{start_date:%m/%d %H:%M}  —  {end_label}  ·  北京时间"
        canvas.create_text(width / 2, self.px(10), anchor="center", fill=MUTED,
                           font=self.detail_font, text=period_label if width >= self.px(390) else "北京时间")
        if pending:
            canvas.create_text(right_edge, self.px(10), anchor="e", fill=MUTED, font=self.detail_font,
                               text=f"○  {PENDING_LABEL}", tags=("qualifier-legend",))
        for price, label in zip(ticks, ylabels):
            y = self._y(price)
            canvas.create_line(left, y, right, y, fill=GRID, tags=("plot-guide",))
            canvas.create_text(left - self.px(11), y, anchor="e", fill=MUTED,
                               font=self.tick_font, text=label, tags=("price-tick",))
        canvas.create_line(left, bottom, right, bottom, fill=AXIS, tags=("plot-guide",))
        self._draw_time_axis()
        if prices:
            self._draw_alert_targets(guides, bool(label_room))
            self._draw_series(visible)
            self._draw_gap_labels(gap_label_space, gap_label_width)
            if self.drag_from is None:
                self._series_image = paint_series(canvas, self.plot_bounds, (
                    "plot-guide", "alert-target", "series-gap", "series", "shared-series", "point"
                ), margin=self.px(13))
        else:
            x, y = (left + right) / 2, (top + bottom) / 2
            errors = any(tier in self.errors for tier in active)
            message = "趋势记录暂不可读" if errors else NO_RECORD
            canvas.create_text(x, y, text=message, justify="center", fill=TEXT,
                               font=self.heading_font, width=right - left - self.px(20), tags=("chart-empty",))
        hints = []
        if any(self.series_gaps.values()):
            hints.append("彩色虚线连接无记录时段")
        if guides:
            hints.append("点线为目标价")
        hints.append("点击价格卡可聚焦曲线")
        if prices:
            hints.append("双击数据点打开商品")
            if self.block_offer is not None:
                hints.append("右键数据点拉黑商品")
            hints.append("滚轮缩放")
        while len(hints) > 1 and self.detail_font.measure("  ·  ".join(hints)) > width - self.px(34):
            hints.pop()
        self.caption.set("  ·  ".join(hints))
        view_width = end - start
        full_width = self.full_range[1] - self.full_range[0]
        self.zoom_in_button.configure(state="normal" if view_width > MIN_VIEW_SECONDS else "disabled")
        self.zoom_out_button.configure(state="normal" if view_width < full_width else "disabled")
        self.reset_button.configure(state="normal" if self.visible_range != self.full_range else "disabled")

    def _draw_gap_labels(self, label_space, label_width):
        _, top, _, bottom = self.plot_bounds
        start, end = self.visible_range
        half_height = self.detail_font.metrics("linespace") / 2 + self.px(2)
        margin = half_height + self.px(4)
        drawing_tags = {"alert-target", "series-gap", "series", "shared-series", "point"}
        for gap_start, gap_end in self.shared_gaps:
            left = self._x(max(start, gap_start))
            right = self._x(min(end, gap_end))
            if right - left < label_width:
                continue
            x = (left + right) / 2
            rows = (top - label_space / 2,) if label_space else (top + margin, bottom - margin)
            for y in rows:
                overlapping = self.canvas.find_overlapping(x - label_width / 2, y - half_height,
                                                          x + label_width / 2, y + half_height)
                if any(drawing_tags.intersection(self.canvas.gettags(item)) for item in overlapping):
                    continue
                self.canvas.create_text(x, y, fill=MUTED, font=self.detail_font,
                                        text=NO_RECORD, tags=("gap-label",))
                break

    def _target_groups(self):
        if self._metric() != "total":
            return []
        low, high = self.price_range
        groups = {}
        active = self._active_tiers()
        for tier in active:
            target = self._alert_targets.get(tier)
            if target is not None and low <= target <= high:
                groups.setdefault(target, []).append(tier)
        entries = []
        for target, tiers in sorted(groups.items(), reverse=True):
            series = SERIES[tiers[0]] if len(tiers) == 1 else {"ink": MUTED, "guide": "#93A4BD"}
            label = "共同目标" if len(tiers) == len(active) > 1 else "·".join(SERIES[tier]["label"] for tier in tiers)
            entries.append((target, f"{label}  ¥{target:,.2f}", series["guide"], series["ink"]))
        return entries

    def _draw_alert_targets(self, guides, show_labels):
        if not guides:
            return
        canvas, px = self.canvas, self.px
        left, top, right, bottom = self.plot_bounds
        label_height = self.detail_font.metrics("linespace")
        gap = label_height + px(3)
        first_y, last_y = top + label_height / 2, bottom - label_height / 2
        previous_y = first_y - gap
        for index, (target, label, stroke, ink) in enumerate(guides):
            y = self._y(target)
            canvas.create_line(left, y, right, y, fill=stroke, dash=(px(1), px(4)),
                               width=px(1), tags=("alert-target",))
            if show_labels:
                available_y = last_y - gap * (len(guides) - index - 1)
                label_y = min(max(y, previous_y + gap), available_y)
                canvas.create_line(right, y, right + px(8), label_y, fill=stroke)
                canvas.create_text(right + px(12), label_y, anchor="w", fill=ink,
                                   font=self.detail_font, text=label, tags=("alert-target-label",))
                previous_y = label_y

    def _draw_time_axis(self):
        left, _, right, bottom = self.plot_bounds
        start, end = self.visible_range
        crosses_midnight = _beijing_time(start).date() != _beijing_time(end).date()
        multiday = end - start >= 2 * DAY_SECONDS
        label_spacing = self.px(103 if crosses_midnight and not multiday else 68)
        count = max(2, (right - left) // label_spacing)
        minimum_step = (end - start) / count
        if multiday:
            minimum_step = max(DAY_SECONDS, minimum_step)
        step = next((size for size in TIME_STEPS if size >= minimum_step), TIME_STEPS[-1])
        first = ceil((start + BEIJING_OFFSET) / step) * step - BEIJING_OFFSET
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
        segments_by_tier = {tier: list(_continuous(points)) for tier, points in visible.items()}
        bridges = {
            tier: [(earlier[-1], later[0]) for earlier, later in zip(segments, segments[1:])]
            for tier, segments in segments_by_tier.items()
        }
        for tier, pairs in bridges.items():
            self.series_gaps[tier] = [(first[0], last[0]) for first, last in pairs]
            for pair in pairs:
                self._line(self.canvas, tier, self._screen_path(pair), width=1.4, gap=True,
                           tags=("series-gap", f"series-gap-{tier}"))
        for tiers, points in _shared_tracks(bridges):
            path = self._screen_path(points)
            for tier, outside in zip(tiers, reversed(range(len(tiers)))):
                self._line(self.canvas, tier, path, width=1.4 + outside, gap=True, tags=("series-gap",))
        for tier, points in visible.items():
            selected, previous_marker_x = [], -float("inf")
            previous_pending_x = -float("inf")
            marker_spacing = self.px(17)
            show_each = len(points) <= 7
            for segment in segments_by_tier[tier]:
                if len(segment) == 1:
                    selected.append(segment[0])
                    previous_marker_x = self._x(segment[0][0])
                    continue
                coordinates = self._screen_path(segment)
                self._line(self.canvas, tier, coordinates, tags=("series", f"series-{tier}"))
                sparse = all(b[0] - a[0] >= marker_spacing for a, b in zip(coordinates, coordinates[1:]))
                for point in segment:
                    x = self._x(point[0])
                    mark_pending = _pending(point) and x - previous_pending_x >= self.px(74)
                    mark_sparse = show_each or (sparse and x - previous_marker_x >= marker_spacing)
                    if mark_pending or mark_sparse:
                        selected.append(point)
                        previous_marker_x = x
                        if _pending(point):
                            previous_pending_x = x
            if points and (not selected or selected[-1] != points[-1]):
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
                              other[1] == price for other_tier in visible)
                self._marker(self.canvas, tier, x, y, _pending(point),
                             nested=overlap, tags=("point", f"point-{tier}"))

    def _screen_path(self, points):
        coordinates = [(self._x(point[0]), self._y(point[1])) for point in points]
        if len(coordinates) > self.canvas.winfo_width():
            coordinates = _compress_segment(coordinates, self.px(3))
        return coordinates

    def _line(self, canvas, tier, coordinates, *, width=2, gap=False, tags=()):
        canvas.create_line(*(number for point in coordinates for number in point), tags=tags,
                           fill=SERIES[tier]["gap" if gap else "ink"], width=max(1, self.px(width)),
                           dash=(self.px(7), self.px(5)) if gap else (),
                           capstyle="round", joinstyle="round")

    def _marker(self, canvas, tier, x, y, pending, tags=(), *, hovered=False, nested=False, background=SURFACE):
        ink = SERIES[tier]["ink"]
        radius = self.px(5.5 if hovered else 4.2 if pending else 3.2)
        if nested:
            radius = self.px(8 - (tier - 1) * 1.5)
        fill, outline = (background, ink) if pending else (ink, background)
        tags += ("pending",) if pending else ()
        paint = dict(fill=fill, outline=outline, width=self.px(1.65) if pending and not nested else 1, tags=tags)
        if tier == 1 or nested:
            canvas.create_oval(x - radius, y - radius, x + radius, y + radius, **paint)
        elif tier == 2:
            canvas.create_polygon(x, y - radius, x + radius, y, x, y + radius, x - radius, y, **paint)
        elif tier == 3:
            canvas.create_rectangle(x - radius, y - radius, x + radius, y + radius, **paint)
        else:
            canvas.create_polygon(x, y - radius, x + radius, y + radius * .7, x - radius, y + radius * .7, **paint)

    def _x(self, timestamp):
        left, _, right, _ = self.plot_bounds
        start, end = self.visible_range
        return left + (timestamp - start) * (right - left) / (end - start)

    def _timestamp_at_x(self, x):
        left, _, right, _ = self.plot_bounds
        start, end = self.visible_range
        return start + (x - left) * (end - start) / (right - left)

    def _hits_sample_x(self, x, bucket):
        sample_x = self._x(bucket)
        # Tk supplies integer screen coordinates even when a point lies between pixels.
        return x == sample_x or x == round(sample_x)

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
        needs_repaint = self.drag_from is not None and self._series_image is None
        self.drag_from = None
        if needs_repaint:
            self._draw()

    def _near_bucket(self, x, y):
        if not self.plot_bounds or not self.visible_times:
            return None
        left, top, right, bottom = self.plot_bounds
        radius = self.px(16)
        if not (left - radius <= x <= right + radius and top - radius <= y <= bottom + radius):
            return None
        moment = self._timestamp_at_x(x)
        index = bisect_left(self.visible_times, moment)
        candidates = self.visible_times[max(index - 1, 0):index + 1]
        bucket = min(candidates, key=lambda value: abs(moment - value))
        if _in_gap(self.shared_gaps, moment) and not self._hits_sample_x(x, bucket):
            return None
        return bucket if abs(self._x(bucket) - x) <= radius else None

    def _clear_hover(self, _=None):
        self.canvas.delete("hover")
        self.hover_bucket = None

    def _hover(self, event):
        if self.drag_from or not self.plot_bounds or not self.visible_times:
            self._clear_hover()
            return
        left, top, right, bottom = self.plot_bounds
        bucket = self._near_bucket(event.x, event.y)
        if bucket is None and not (left <= event.x <= right and top <= event.y <= bottom):
            self._clear_hover()
            return
        timestamp = self._timestamp_at_x(event.x) if bucket is None else bucket
        key = ("gap", int(timestamp) // 60) if bucket is None else bucket
        if key == self.hover_bucket:
            return
        self._clear_hover()
        self.hover_bucket = key
        canvas, px = self.canvas, self.px
        pad = px(10)
        width = min(px(310), canvas.winfo_width() - pad * 4)
        compact = canvas.winfo_height() < px(300)
        x = event.x if bucket is None else self._x(bucket)
        canvas.create_line(x, top, x, bottom, fill="#8B9CB4", dash=(3, 4), tags=("hover",))
        rows = [(_beijing_time(timestamp).strftime("%m-%d %H:%M · 北京时间"), TEXT, self.heading_font, "hover-time")]
        active = self._active_tiers()
        if bucket is None:
            rows.append((NO_RECORD, MUTED, self.axis_font, "hover-gap"))
        for tier in active if bucket is not None else ():
            style = SERIES[tier]
            point = self.series_data[tier].get(bucket)
            if not point:
                rows.append((f"{style['label']}  ·  {NO_RECORD}", MUTED, self.axis_font, f"hover-tier-{tier}"))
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
                                                  other[1] == price for other_tier in active))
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

    def _point_choices(self, event, radius):
        if not self.plot_bounds or not self.visible_times:
            return []
        left, top, right, bottom = self.plot_bounds
        if not (left - radius <= event.x <= right + radius and top - radius <= event.y <= bottom + radius):
            return []
        start, end = self.visible_range
        scale = (end - start) / (right - left)
        moment = self._timestamp_at_x(event.x)
        begin = bisect_left(self.visible_times, moment - radius * scale)
        stop = bisect_right(self.visible_times, moment + radius * scale)
        nearby, active = [], self._active_tiers()
        for bucket in self.visible_times[begin:stop]:
            hit_sample = self._hits_sample_x(event.x, bucket)
            for tier in active:
                point = self.series_data[tier].get(bucket)
                if point and point[2].get("url"):
                    if not hit_sample and _in_gap(self.series_gaps.get(tier, ()), moment):
                        continue
                    distance = hypot(event.x - self._x(bucket), event.y - self._y(point[1]))
                    if distance <= radius:
                        nearby.append((distance, bucket, tier, point))
        if not nearby:
            return []
        nearby.sort()
        closest, sample_time, _, _ = nearby[0]
        return [(tier, point) for distance, bucket, tier, point in nearby
                if bucket == sample_time and distance - closest <= self.px(4)]

    def _show_point_menu(self, event, actions):
        if self.point_menu is None:
            self.point_menu = tk.Menu(self, tearoff=False)
        else:
            self.point_menu.delete(0, "end")
        menu = self.point_menu
        for label, command in actions:
            menu.add_command(label=label, command=command)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_point(self, event):
        choices = self._point_choices(event, self.px(14))
        if len(choices) == 1:
            self.open_url(choices[0][1][2]["url"])
        elif choices:
            actions = [(f"打开{SERIES[tier]['label']}商品 · {self._amount(point[1])}",
                        lambda url=point[2]["url"]: self.open_url(url))
                       for tier, point in choices]
            self._show_point_menu(event, actions)

    def _block_point(self, event):
        if self.block_offer is None:
            return
        actions = []
        for tier, (_, price, row) in self._point_choices(event, self.px(8)):
            who = " ".join(str(row.get("shop") or row.get("title") or "").split())
            who = who[:23] + "…" if len(who) > 24 else who
            label = f"拉黑商品 · {SERIES[tier]['label']} {self._amount(price)}"
            if who:
                label += f" · {who}"
            actions.append((label, lambda offer=dict(row, tier=tier): self.block_offer(offer)))
        if actions:
            self._show_point_menu(event, actions)
            return "break"
