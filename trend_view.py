"""Compare first-, second- and third-car minima on a shared time axis."""

from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
from math import ceil, floor, hypot, isfinite, log10
import tkinter as tk
from tkinter import font, ttk

from market_metrics import LEGACY_BUCKET_SECONDS, REFRESH_SECONDS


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
PENDING_LABEL = "到期待核"
TEXT = "#14252d"
MUTED = "#51646d"
GRID = "#e4ecef"
AXIS = "#ccd9e0"
SURFACE = "#ffffff"
SERIES = {
    1: {"label": "头车", "ink": "#d66b2f", "tint": "#fff4eb"},
    2: {"label": "二车", "ink": "#00756f", "tint": "#effaf7"},
    3: {"label": "三车", "ink": "#7047bc", "tint": "#f5f1fc"},
}


def _beijing_time(timestamp):
    return datetime.fromtimestamp(timestamp, tz=BEIJING)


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
        super().__init__(parent, padding=px(14))
        self.query = query
        self.px = px
        self.open_url = open_url
        self.show_quotes = show_quotes
        self.axis_font = font.nametofont("TkDefaultFont")
        self.heading_font = self.axis_font.copy()
        self.heading_font.configure(weight="bold")
        self.value_font = self.heading_font.copy()
        self.value_font.configure(size=18)
        self.metric = tk.StringVar(self, value=TOTAL_LABEL)
        self.period = tk.StringVar(self, value=TODAY_LABEL)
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
        self.errors = set()
        self.series_data = {tier: {} for tier in SERIES}
        self.times = []
        self.visible_times = []

        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, px(11)))
        self._selector(controls, self.metric, (TOTAL_LABEL, HOURLY_LABEL), 12)
        self._selector(controls, self.period, (TODAY_LABEL, HISTORY_LABEL), 9)
        if self.show_quotes is not None:
            ttk.Button(controls, text="查看报价", command=lambda: self._show_quotes()).pack(side="left")
        self.reset_button = ttk.Button(controls, text="恢复范围", command=self._reset)
        self.reset_button.pack(side="right")
        self.zoom_out_button = ttk.Button(controls, text="缩小", command=lambda: self._zoom(2))
        self.zoom_out_button.pack(side="right", padx=(0, px(6)))
        self.zoom_in_button = ttk.Button(controls, text="放大", command=lambda: self._zoom(.5))
        self.zoom_in_button.pack(side="right", padx=(0, px(6)))

        cards = ttk.Frame(self)
        cards.pack(fill="x", pady=(0, px(11)))
        for column in range(len(SERIES)):
            cards.columnconfigure(column, weight=1, uniform="tier")
        for column, tier in enumerate(SERIES):
            self._build_summary(cards, column, tier)

        self.canvas = tk.Canvas(self, background=SURFACE, highlightthickness=1,
                                highlightbackground=AXIS, borderwidth=0, height=px(170))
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
        ttk.Label(self, textvariable=self.caption, style="Muted.TLabel").pack(
            anchor="w", pady=(px(7), 0))

    def _build_summary(self, cards, column, tier):
        px, style = self.px, SERIES[tier]
        background, ink = style["tint"], style["ink"]
        card = tk.Frame(cards, background=background, padx=px(12), pady=px(8))
        card.grid(row=0, column=column, sticky="ew", padx=((0, px(5)) if column == 0 else (px(5), 0)))
        card.columnconfigure(1, weight=1)
        glyph = tk.Canvas(card, width=px(27), height=px(16), borderwidth=0, highlightthickness=0,
                          background=background)
        glyph.grid(row=0, column=0, sticky="w", padx=(0, px(7)))
        self._line(glyph, tier, [(px(2), px(8)), (px(25), px(8))])
        self._marker(glyph, tier, px(14), px(8), False, background=background)
        tk.Label(card, text=style["label"], font=self.heading_font, background=background,
                 foreground=ink).grid(row=0, column=1, sticky="w")
        if self.show_quotes is not None:
            ttk.Button(card, text=f"看{style['label']}报价",
                       command=lambda: self._show_quotes(tier)).grid(row=0, column=2, rowspan=2, sticky="ne")
        value, detail = tk.StringVar(card), tk.StringVar(card)
        tk.Label(card, textvariable=value, font=self.value_font, background=background,
                 foreground=ink).grid(row=1, column=0, columnspan=2, sticky="w")
        tk.Label(card, textvariable=detail, background=background, foreground=MUTED).grid(
            row=2, column=0, columnspan=3, sticky="w")
        self.summary[tier] = (value, detail)

    def _selector(self, toolbar, variable, choices, width):
        box = ttk.Combobox(toolbar, textvariable=variable, values=choices,
                           state="readonly", width=width)
        box.pack(side="left", padx=(0, self.px(7)))
        box.bind("<<ComboboxSelected>>", lambda _: self.reload(reset=True))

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
        midnight = datetime.combine(now.date(), time.min, tzinfo=BEIJING).timestamp()
        now_timestamp = now.timestamp()
        now_bucket = int(now_timestamp) // REFRESH_SECONDS * REFRESH_SECONDS
        today = self.period.get() == TODAY_LABEL
        earliest = now_timestamp - 14 * DAY_SECONDS - REFRESH_SECONDS
        start = midnight if today else earliest
        end = midnight + DAY_SECONDS if today else now_bucket + REFRESH_SECONDS
        selection = (metric, today, now.date() if today else None)
        old_view, old_selection = self.visible_range, self.selection
        unzoomed = self.visible_range == self.full_range

        self.errors.clear()
        for tier in SERIES:
            try:
                self.series_data[tier] = _observations(self.query(tier, metric), start, now_timestamp + 1)
            except Exception:
                self.series_data[tier] = {}
                self.errors.add(tier)
            self._update_summary(tier)
        self.times = sorted(set().union(*self.series_data.values()))
        if today and self.times:
            first, last = self.times[0], self.times[-1]
            padding = min(1800, max(600, (3600 - (last - first)) / 2))
            start = max(midnight, first - padding)
            end = min(midnight + DAY_SECONDS, last + padding)
            if end - start < 3600:
                start = min(start, end - 3600) if end - midnight >= 3600 else midnight
                end = max(end, start + 3600)
        self.full_range = (start, end)
        self.selection = selection
        if reset or unzoomed or selection != old_selection:
            self.visible_range = self.full_range
        else:
            self.visible_range = self._bounded(*old_view)
        self._draw()

    def _update_summary(self, tier):
        value, detail = self.summary[tier]
        observations = self.series_data[tier]
        if not observations:
            value.set("—")
            detail.set("趋势记录读取失败" if tier in self.errors else "所选时段暂无采样")
            return
        point = observations[max(observations)]
        recorded = _row_time(point).strftime("%m-%d %H:%M")
        status = f" · {PENDING_LABEL}" if _pending(point) else ""
        value.set(self._amount(point[1]))
        detail.set(f"最近记录 {recorded}{status}")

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
        self.plot_bounds = None
        if width < self.px(240) or height < self.px(145) or self.selection is None:
            return
        start, end = self.visible_range
        self.visible_times = self.times[bisect_left(self.times, start):bisect_right(self.times, end)]
        visible = {tier: [points[bucket] for bucket in self.visible_times if bucket in points]
                   for tier, points in self.series_data.items()}
        prices = [point[1] for points in visible.values() for point in points]
        ticks = _price_ticks(prices, max(3, min(6, height // self.px(62)))) if prices else []
        ylabels = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in ticks]
        label_width = max((self.axis_font.measure(label) for label in ylabels), default=0)
        left = max(self.px(60), label_width + self.px(23))
        top, right, bottom = self.px(43), width - self.px(36), height - self.px(47)
        self.plot_bounds = (left, top, right, bottom)
        self.price_range = (ticks[0], ticks[-1]) if ticks else (0, 1)
        heading = "最低每小时估价（元/小时）" if self._metric() == "hourly" else "最低总价（元）"
        canvas.create_text(self.px(17), self.px(21), anchor="w", fill=TEXT, font=self.heading_font, text=heading)
        if any(_pending(point) for points in visible.values() for point in points):
            x, y = width - self.px(17), self.px(21)
            canvas.create_text(x, y, anchor="e", fill=MUTED, font=self.axis_font,
                               text=f"空心标记 · {PENDING_LABEL}", tags=("qualifier-legend",))
        self._draw_time_axis(self.selection[1])
        for price, label in zip(ticks, ylabels):
            y = self._y(price)
            canvas.create_line(left, y, right, y, fill=GRID)
            canvas.create_text(left - self.px(9), y, anchor="e", fill=MUTED, font=self.axis_font, text=label)
        canvas.create_line(left, top, left, bottom, right, bottom, fill=AXIS)
        if prices:
            self._draw_series(visible)
        else:
            message = "所选时段暂无最低价记录" if not self.errors else "趋势记录暂不可读"
            if self.show_quotes is not None:
                message += "\n可点「查看报价」核对采样情况"
            canvas.create_text((left + right) / 2, (top + bottom) / 2, text=message, justify="center",
                               fill=MUTED, font=self.axis_font, width=right - left - self.px(20))
        caption = "北京时间"
        if prices:
            caption += " · 滚轮缩放，拖动平移 · 双击数据点打开商品"
        self.caption.set(caption)
        view_width = end - start
        full_width = self.full_range[1] - self.full_range[0]
        self.zoom_in_button.configure(state="normal" if view_width > MIN_VIEW_SECONDS else "disabled")
        self.zoom_out_button.configure(state="normal" if view_width < full_width else "disabled")
        self.reset_button.configure(state="normal" if self.visible_range != self.full_range else "disabled")

    def _draw_time_axis(self, today):
        left, top, right, bottom = self.plot_bounds
        start, end = self.visible_range
        count = max(2, (right - left) // self.px(105))
        minimum_step = (end - start) / count
        step = next((size for size in TIME_STEPS if size >= minimum_step), TIME_STEPS[-1])
        first = ceil((start + BEIJING_OFFSET) / step) * step - BEIJING_OFFSET
        pattern = "%H:%M" if today else "%m-%d\n%H:%M"
        if step >= DAY_SECONDS:
            pattern = "%m-%d"
        for stamp in range(first, floor(end) + 1, step):
            x = self._x(stamp)
            self.canvas.create_line(x, top, x, bottom, fill=GRID, dash=(2, 5))
            self.canvas.create_text(x, bottom + self.px(10), anchor="n", fill=MUTED,
                                    font=self.axis_font, text=_beijing_time(stamp).strftime(pattern))

    def _draw_series(self, visible):
        markers = {}
        left, _, right, _ = self.plot_bounds
        for tier, points in visible.items():
            show_each = len(points) < (right - left) / self.px(10)
            selected = []
            for segment in _continuous(points):
                if len(segment) > 1:
                    coordinates = [(self._x(point[0]), self._y(point[1])) for point in segment]
                    if len(coordinates) > self.canvas.winfo_width():
                        coordinates = _compress_segment(coordinates, self.px(3))
                    self._line(self.canvas, tier, coordinates, tags=("series", f"series-{tier}"))
                selected.extend(point for point in segment if show_each or len(segment) == 1 or _pending(point))
            markers[tier] = selected
        for tier, points in markers.items():
            for point in points:
                bucket, price, _ = point
                overlap = any(other_tier != tier and
                              (other := self.series_data[other_tier].get(bucket)) is not None and
                              other[1] == price for other_tier in SERIES)
                self._marker(self.canvas, tier, self._x(bucket), self._y(price), _pending(point),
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
        fraction = .5 if pointer is None else min(1, max(0, (pointer - left) / (right - left)))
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

    def _hover(self, event):
        self._clear_hover()
        if self.drag_from or (bucket := self._near_bucket(event.x, event.y)) is None:
            return
        canvas, px = self.canvas, self.px
        pad = px(10)
        width = min(px(310), canvas.winfo_width() - pad * 4)
        compact = canvas.winfo_height() < px(225)
        x = self._x(bucket)
        _, top, _, bottom = self.plot_bounds
        canvas.create_line(x, top, x, bottom, fill="#91a5ae", dash=(3, 4), tags=("hover",))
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
        box = canvas.create_rectangle(left - pad, top - pad, right + pad, bottom + pad,
                                      fill=SURFACE, outline=AXIS, tags=("tooltip", "hover"))
        canvas.tag_lower(box, first)
        dx = x + px(18)
        if dx + right + 2 * pad > canvas.winfo_width():
            dx = max(2 * pad, x - right - 2 * pad)
        dy = max(2 * pad, min(event.y + px(11), canvas.winfo_height() - bottom - 2 * pad))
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
