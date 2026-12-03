"""Display two-minute price observations without connecting through missing samples."""

from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
from math import ceil, floor, hypot, isfinite, log10
import tkinter as tk
from tkinter import font, ttk


BEIJING = timezone(timedelta(hours=8))
BUCKET_SECONDS = 120
DAY_SECONDS = 24 * 60 * 60
BEIJING_OFFSET = 8 * 60 * 60
TIME_STEPS = (120, 300, 600, 900, 1800, 3600, 7200, 10800, 14400, 21600,
              43200, DAY_SECONDS, 2 * DAY_SECONDS, 3 * DAY_SECONDS, 7 * DAY_SECONDS)
TOTAL_LABEL = "总价"
HOURLY_LABEL = "每小时估价"
TODAY_LABEL = "当天"
HISTORY_LABEL = "近 14 天"
PENDING_LABEL = "到期待核"
TEXT = "#192f2b"
MUTED = "#506962"
ACCENT = "#126853"
PENDING = "#a25713"
GRID = "#e4eeea"
AXIS = "#9bb1a8"
SURFACE = "#ffffff"


def _beijing_time(timestamp):
    return datetime.fromtimestamp(timestamp, tz=BEIJING)


def _price_ticks(prices, count):
    minimum, maximum = min(prices), max(prices)
    spread = maximum - minimum
    padding = spread * .15 if spread else max(.03, abs(minimum) * .07)
    low = max(0, minimum - padding)
    high = maximum + padding
    guess = max(.01, (high - low) / count)
    magnitude = 10 ** floor(log10(guess))
    step = next(multiplier * magnitude for multiplier in (1, 2, 2.5, 5, 10)
                if multiplier * magnitude >= guess)
    start = floor(low / step)
    end = ceil(high / step)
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


class TrendView(ttk.Frame):
    def __init__(self, parent, query, px, open_url, show_quotes=None):
        super().__init__(parent, padding=px(10))
        self.query = query
        self.px = px
        self.open_url = open_url
        self.show_quotes = show_quotes
        self.axis_font = font.nametofont("TkDefaultFont")
        self.tier = tk.StringVar(self, value="二车")
        self.metric = tk.StringVar(self, value=TOTAL_LABEL)
        self.period = tk.StringVar(self, value=TODAY_LABEL)
        self.caption = tk.StringVar(self)
        self.symbol = "¥"
        self.points = []
        self.times = []
        self.full_range = (0, 0)
        self.visible_range = (0, 0)
        self.visible_points = []
        self.plot_bounds = None
        self.price_range = None
        self.drag_from = None
        self.resize_job = None
        self.selection = None
        self.error = ""

        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, px(8)))
        self._selector(controls, self.tier, ("二车", "三车"), 6)
        self._selector(controls, self.metric, (TOTAL_LABEL, HOURLY_LABEL), 12)
        self._selector(controls, self.period, (TODAY_LABEL, HISTORY_LABEL), 9)
        if self.show_quotes is not None:
            ttk.Button(controls, text="查看报价", command=self._show_quotes).pack(side="left")
        self.reset_button = ttk.Button(controls, text="恢复范围", command=self._reset)
        self.reset_button.pack(side="right")
        self.zoom_out_button = ttk.Button(controls, text="缩小", command=lambda: self._zoom(2))
        self.zoom_out_button.pack(side="right", padx=(0, px(6)))
        self.zoom_in_button = ttk.Button(controls, text="放大", command=lambda: self._zoom(.5))
        self.zoom_in_button.pack(side="right", padx=(0, px(6)))

        self.canvas = tk.Canvas(self, background=SURFACE, highlightthickness=1,
                                highlightbackground=AXIS, borderwidth=0)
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
        ttk.Label(self, textvariable=self.caption, style="Muted.TLabel").pack(
            anchor="w", pady=(px(5), 0))

    def _selector(self, toolbar, variable, choices, width):
        box = ttk.Combobox(toolbar, textvariable=variable, values=choices,
                           state="readonly", width=width)
        box.pack(side="left", padx=(0, self.px(7)))
        box.bind("<<ComboboxSelected>>", lambda _: self.reload(reset=True))

    def _selected_series(self):
        tier = 3 if self.tier.get() == "三车" else 2
        metric = "hourly" if self.metric.get() == HOURLY_LABEL else "total"
        return tier, metric

    def _show_quotes(self):
        self.show_quotes(*self._selected_series())

    def reload(self, reset=False):
        tier, metric = self._selected_series()
        now = datetime.now(BEIJING)
        midnight = datetime.combine(now.date(), time.min, tzinfo=BEIJING).timestamp()
        now_bucket = floor(now.timestamp() / BUCKET_SECONDS) * BUCKET_SECONDS
        today = self.period.get() == TODAY_LABEL
        earliest = floor((now.timestamp() - 14 * DAY_SECONDS) / BUCKET_SECONDS) * BUCKET_SECONDS
        start = midnight if today else earliest
        end = midnight + DAY_SECONDS if today else now_bucket + BUCKET_SECONDS
        selection = (tier, metric, today, now.date() if today else None)
        unzoomed = self.visible_range == self.full_range
        old_view = self.visible_range
        old_selection = self.selection

        self.error = ""
        try:
            observations = self.query(tier, metric)
        except Exception as exc:
            observations = []
            self.error = f"读取趋势记录失败 · {exc}"
        prices_by_bucket = {}
        for row in observations:
            try:
                bucket = int(row["bucket"])
                price = float(row["value"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if start <= bucket <= now_bucket and isfinite(price) and 0 <= price <= 1_000_000_000:
                prices_by_bucket[bucket] = (bucket, price, row)
        self.times = sorted(prices_by_bucket)
        self.points = [prices_by_bucket[bucket] for bucket in self.times]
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

    def _schedule_draw(self, _):
        if self.resize_job is not None:
            self.after_cancel(self.resize_job)
        self.resize_job = self.after(35, self._paint_scheduled)

    def _paint_scheduled(self):
        self.resize_job = None
        self._draw()

    def _draw(self):
        canvas = self.canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        canvas.delete("all")
        self.plot_bounds = None
        self.visible_points = []
        if width < self.px(240) or height < self.px(150) or self.selection is None:
            return
        start, end = self.visible_range
        begin = bisect_left(self.times, start)
        stop = bisect_right(self.times, end)
        self.visible_points = self.points[begin:stop]
        self.visible_times = self.times[begin:stop]
        _, metric, today, _ = self.selection
        ticks = _price_ticks([point[1] for point in self.visible_points],
                             max(3, min(6, height // self.px(67)))) if self.visible_points else []
        label_width = max((self.axis_font.measure(f"{self.symbol}{value:,.2f}") for value in ticks),
                          default=0)
        left = max(self.px(61), label_width + self.px(22))
        top, right, bottom = self.px(40), width - self.px(35), height - self.px(48)
        self.plot_bounds = (left, top, right, bottom)
        self.price_range = (ticks[0], ticks[-1]) if ticks else (0, 1)
        canvas.create_text(self.px(16), self.px(14), anchor="nw", fill=TEXT,
                           font=self.axis_font,
                           text="最低每小时估价（元/小时）" if metric == "hourly" else "最低总价（元）")
        if any(row.get("qualifier") == PENDING_LABEL for _, _, row in self.visible_points):
            self._draw_qualifier_legend(width)
        if not self.error:
            self._draw_time_axis(today)
        canvas.create_line(left, top, left, bottom, fill=AXIS)
        canvas.create_line(left, bottom, right, bottom, fill=AXIS)
        if ticks:
            self._draw_prices(ticks)
        else:
            message = self.error or "此时间范围暂无采样点。"
            if self.show_quotes is not None and not self.error:
                message += "\n点击「查看报价」，按曲线参与情况筛选并核对本轮原因。"
            canvas.create_text((left + right) / 2, (top + bottom) / 2, text=message, justify="center",
                               fill=MUTED, font=self.axis_font, width=right - left - self.px(20))
        caption = f"显示 {len(self.visible_points)} 个采样点 · 北京时间"
        if self.visible_points:
            caption += " · 双击数据点打开商品"
        self.caption.set(caption)
        view_width = end - start
        full_width = self.full_range[1] - self.full_range[0]
        zoomed = self.visible_range != self.full_range
        self.zoom_in_button.configure(state="normal" if view_width > BUCKET_SECONDS * 6 else "disabled")
        self.zoom_out_button.configure(state="normal" if view_width < full_width else "disabled")
        self.reset_button.configure(state="normal" if zoomed else "disabled")

    def _draw_time_axis(self, today):
        left, top, right, bottom = self.plot_bounds
        start, end = self.visible_range
        # Align larger ticks to local midnight or a local clock boundary.
        count = max(2, (right - left) // self.px(100))
        minimum_step = (end - start) / count
        step = next((size for size in TIME_STEPS if size >= minimum_step), TIME_STEPS[-1])
        first = ceil((start + BEIJING_OFFSET) / step) * step - BEIJING_OFFSET
        pattern = "%H:%M" if today else "%m-%d\n%H:%M"
        if step >= DAY_SECONDS:
            pattern = "%m-%d"
        for stamp in range(first, floor(end) + 1, step):
            x = self._x(stamp)
            self.canvas.create_line(x, top, x, bottom, fill=GRID)
            self.canvas.create_text(x, bottom + self.px(8), anchor="n", fill=MUTED,
                                    font=self.axis_font, text=_beijing_time(stamp).strftime(pattern))

    def _draw_qualifier_legend(self, width):
        right = width - self.px(16)
        y = self.px(22)
        self.canvas.create_text(right, y, fill=TEXT, font=self.axis_font, anchor="e",
                                text=PENDING_LABEL, tags=("qualifier_legend",))
        x = right - self.axis_font.measure(PENDING_LABEL) - self.px(9)
        self._draw_marker(x, y, pending=True, tags=("qualifier_legend",))

    def _draw_prices(self, ticks):
        left, _, right, _ = self.plot_bounds
        for price in ticks:
            y = self._y(price)
            self.canvas.create_line(left, y, right, y, fill=GRID)
            self.canvas.create_text(left - self.px(8), y, anchor="e", fill=MUTED,
                                    font=self.axis_font, text=f"{self.symbol}{price:,.2f}")
        segment = []
        last_bucket = None
        show_all_markers = len(self.visible_points) < (right - left) / self.px(9)
        for bucket, price, row in self.visible_points:
            if last_bucket is not None and bucket - last_bucket != BUCKET_SECONDS:
                self._draw_segment(segment, show_all_markers)
                segment = []
            segment.append((self._x(bucket), self._y(price), row.get("qualifier") == PENDING_LABEL))
            last_bucket = bucket
        if segment:
            self._draw_segment(segment, show_all_markers)

    def _draw_segment(self, segment, show_markers):
        coordinates = [(x, y) for x, y, _ in segment]
        if len(coordinates) > 1:
            drawing = coordinates
            if len(coordinates) > self.canvas.winfo_width():
                drawing = _compress_segment(coordinates, self.px(3))
            flattened = [coordinate for point in drawing for coordinate in point]
            self.canvas.create_line(*flattened, fill=ACCENT, width=self.px(2),
                                    joinstyle="round", tags=("series",))
        if show_markers or len(segment) == 1:
            for x, y, pending in segment:
                self._draw_marker(x, y, pending, tags=("point",))
        else:
            pending_points = [(x, y) for x, y, pending in segment if pending]
            if len(pending_points) > self.canvas.winfo_width():
                pending_points = _compress_segment(pending_points, self.px(3))
            for x, y in pending_points:
                self._draw_marker(x, y, pending=True, tags=("point",))

    def _draw_marker(self, x, y, pending, tags, hovered=False):
        radius = self.px(5 if hovered else 4 if pending else 3)
        tags += ("pending",) if pending else ()
        self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                fill=PENDING if pending else ACCENT, outline=SURFACE,
                                width=2 if hovered else 1, tags=tags)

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
        minimum = BUCKET_SECONDS * 6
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

    def _nearest(self, x, y):
        if not self.visible_points or not self.plot_bounds:
            return None
        left, top, right, bottom = self.plot_bounds
        radius = self.px(12)
        if not (left - radius <= x <= right + radius and top - radius <= y <= bottom + radius):
            return None
        start, end = self.visible_range
        scale = (end - start) / (right - left)
        moment = start + (x - left) * scale
        begin = bisect_left(self.visible_times, moment - radius * scale)
        stop = bisect_right(self.visible_times, moment + radius * scale)
        best_distance = radius
        nearest = None
        for point in self.visible_points[begin:stop]:
            bucket, price, _ = point
            distance = hypot(x - self._x(bucket), y - self._y(price))
            if distance <= best_distance:
                nearest = point
                best_distance = distance
        return nearest

    def _clear_hover(self, _=None):
        self.canvas.delete("hover")

    def _hover(self, event):
        self._clear_hover()
        if self.drag_from:
            return
        point = self._nearest(event.x, event.y)
        if point is None:
            return
        bucket, price, row = point
        x, y = self._x(bucket), self._y(price)
        time_label = row.get("checked_at") or _beijing_time(bucket).strftime("%Y-%m-%d %H:%M:%S")
        unit = "/小时" if self.metric.get() == HOURLY_LABEL else ""
        place = " · ".join(str(row[key]) for key in ("source", "shop") if row.get(key))
        title = str(row.get("title") or "")
        pending = row.get("qualifier") == PENDING_LABEL
        time_price = f"{time_label}   {self.symbol}{price:,.2f}{unit}"
        if pending:
            time_price += f" · {PENDING_LABEL}"
        text = "\n".join(line for line in (time_price, place, title) if line)
        canvas = self.canvas
        pad = self.px(8)
        label_width = min(self.px(320), canvas.winfo_width() - pad * 4)
        self._draw_marker(x, y, pending, tags=("hover",), hovered=True)
        label = canvas.create_text(x + pad * 2, y + pad, anchor="nw", text=text, fill=TEXT,
                                   font=self.axis_font, width=label_width, tags=("hover",))
        left, top, right, bottom = canvas.bbox(label)
        move_x = min(0, canvas.winfo_width() - pad * 2 - right)
        move_y = min(0, canvas.winfo_height() - pad * 2 - bottom)
        canvas.move(label, move_x, move_y)
        left, top, right, bottom = canvas.bbox(label)
        box = canvas.create_rectangle(left - pad, top - pad, right + pad, bottom + pad,
                                      fill="#f3faf7", outline=AXIS, tags=("hover",))
        canvas.tag_lower(box, label)

    def _open_point(self, event):
        point = self._nearest(event.x, event.y)
        if point and point[2].get("url"):
            self.open_url(point[2]["url"])
