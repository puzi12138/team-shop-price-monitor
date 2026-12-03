import ctypes
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from queue import Empty, Queue
import sys
from threading import Thread
from time import monotonic
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
from urllib.parse import urlsplit
import webbrowser

from trend_view import TrendView


REFRESH_SECONDS = 120
BEIJING = timezone(timedelta(hours=8))
BACKGROUND = "#f1f5f4"
SURFACE = "#ffffff"
TEXT = "#192f2b"
MUTED = "#506962"
ACCENT = "#126853"
ACCENT_DARK = "#0c5140"
BORDER = "#d7e2de"
TIER_VALUES = {"二车": 2, "三车": 3}
TIER_NAMES = {str(tier): name for name, tier in TIER_VALUES.items()}
TREND_ALL = "全部报价"
TREND_FILTERS = {
    "参与总价曲线": ("trend_total", True),
    "参与小时价曲线": ("trend_hourly", True),
    "未计入总价": ("trend_total", False),
}

QUOTE_COLUMNS = (
    ("tier", "车次", 60, "center"),
    ("source", "来源", 82, "center"),
    ("shop", "店铺", 118, "w"),
    ("title", "商品", 320, "w"),
    ("total_price", "总价", 90, "e"),
    ("hourly_price", "每小时估价", 106, "e"),
    ("stock", "库存", 80, "center"),
    ("trend", "曲线比对", 106, "center"),
    ("change", "变动", 100, "center"),
    ("status", "状态", 132, "w"),
    ("checked_at", "本机采样（北京）", 158, "center"),
    ("source_time", "PriceAI 记录（北京）", 163, "center"),
)
SHOP_COLUMNS = (
    ("name", "店铺", 156, "w"),
    ("url", "网址", 500, "w"),
    ("enabled", "监控", 76, "center"),
    ("origin", "添加方式", 104, "w"),
)
STATUS_COLUMNS = (
    ("name", "来源", 186, "w"),
    ("checked_at", "检查时间（北京）", 158, "center"),
    ("message", "结果", 530, "w"),
)
HISTORY_COLUMNS = (
    ("checked_at", "本机采样（北京）", 190, "center"),
    ("total_price", "总价", 158, "e"),
    ("hourly_price", "每小时估价", 132, "e"),
    ("stock", "库存", 106, "center"),
)
ALERT_COLUMNS = (
    ("checked_at", "提醒时间（北京）", 158, "center"),
    ("tier", "车次", 60, "center"),
    ("source", "来源", 82, "center"),
    ("shop", "店铺", 118, "w"),
    ("title", "商品", 320, "w"),
    ("price", "总价", 90, "e"),
    ("reason", "原因", 115, "w"),
    ("delivery", "提醒状态", 145, "w"),
)


def _stock_label(stock):
    if stock is True:
        return "有货"
    if stock is False:
        return "缺货"
    return "库存未知"


def _trend_label(row):
    total = row.get("trend_total")
    hourly = row.get("trend_hourly")
    if total is True:
        return "总价和小时价" if hourly is True else "总价"
    if hourly is True:
        return "小时价"
    return "未计入" if total is False and hourly is False else "待评估"


def _trend_detail(row, label, decision_field, reason_field):
    included = row.get(decision_field)
    decision = "参与比对" if included is True else "未计入" if included is False else "待评估"
    reason = str(row.get(reason_field) or "").strip()
    return " · ".join(part for part in (label, decision, reason) if part)


def _price_number(row, field):
    if field == "total_price" and field not in row:
        field = "price"
    try:
        number = Decimal(str(row.get(field)))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _price_label(row, field="price"):
    number = _price_number(row, field)
    if number is None:
        return "—"
    code = str(row.get("currency") or "").strip().upper()
    symbols = {"CNY": "¥", "RMB": "¥", "USD": "$", "EUR": "€", "GBP": "£",
               "JPY": "JP¥", "HKD": "HK$", "TWD": "NT$"}
    if code in symbols:
        return f"{symbols[code]}{number:.2f}"
    return f"{number:.2f} {code}".strip()


def _price_key(row, field="price"):
    number = _price_number(row, field)
    if number is None:
        return None
    code = str(row.get("currency") or "").strip().upper()
    return ("CNY" if code == "RMB" else code, number)


def _history_total(row):
    if row.get("total_price") is not None:
        return _price_label(row, "total_price")
    value = _price_label(row)
    return f"{value}（旧单价）" if value != "—" else value


def _quote_key(row):
    offer_id = row.get("id")
    if offer_id is not None:
        return ("offer", offer_id)
    return (row.get("scope") or row.get("source"), row.get("shop"), row.get("url"),
            row.get("variant") or row.get("title"), row.get("tier"))


def _source_time(row):
    value = str(row.get("source_time") or "").strip()
    if row.get("source") != "PriceAI" or not value:
        return ""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S") if moment.tzinfo else ""
    except (ValueError, OverflowError):
        return ""


def _public_url(value):
    if any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("网址里有空格或无效字符。")
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError as exc:
        raise ValueError("请输入有效的店铺或商品网址。") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("请输入 http 或 https 开头的网址。")
    if parts.username is not None or parts.password is not None:
        raise ValueError("请使用无需在网址中填写账号密码的链接。")
    return host


class DesktopMonitor:
    def __init__(self, window, api):
        self.window = window
        self.api = api
        self.events = Queue()
        self.refreshing = False
        self.refresh_requested = False
        self.setting_quote_filters = False
        self.last_started = None
        self.last_quote_poll = None
        self.quotes = []
        self.quote_rows = {}
        self.shop_rows = {}
        self.status_rows = {}
        self.alert_rows = {}
        self.sort_column = "total_price"
        self.sort_descending = False
        self.automatic = tk.BooleanVar(window, value=True)
        self.tier = tk.StringVar(window, value="二车")
        self.alert_tier = tk.StringVar(window, value="二车")
        self.source = tk.StringVar(window, value="全部来源")
        self.stock = tk.StringVar(window, value="全部库存")
        self.trend_filter = tk.StringVar(window, value=TREND_ALL)
        self.search = tk.StringVar(window)
        self.shop_name = tk.StringVar(window)
        self.shop_url = tk.StringVar(window)
        self.shop_import_status = tk.StringVar(window)
        self.quote_count = tk.StringVar(window)
        self.quote_trend_detail = tk.StringVar(window)
        self.next_refresh = tk.StringVar(window)
        self.progress = tk.StringVar(window, value="等待采样")
        self.status_detail = tk.StringVar(window)
        self.alert_detail = tk.StringVar(window)
        self.alert_summary = tk.StringVar(window)
        self._style()
        self._build()
        self._reload_saved()
        self.window.after(150, self._start_refresh)
        self.window.after(200, self._tick)

    def _style(self):
        window = self.window
        window.title("二车 · 三车价格监控")
        window.configure(background=BACKGROUND)
        self.dpi_scale = max(1, window.winfo_fpixels("1i") / 96)
        available_width = window.winfo_screenwidth()
        available_height = window.winfo_screenheight()
        window.minsize(min(self._px(790), available_width),
                       min(self._px(490), available_height))
        width = min(self._px(1370), int(available_width * .96))
        height = min(self._px(735), int(available_height * .88))
        window.geometry(f"{width}x{height}")

        family = "Microsoft YaHei UI" if sys.platform == "win32" else "TkDefaultFont"
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
            default_font = font.nametofont(name)
            if sys.platform == "win32":
                default_font.configure(family=family)
            default_font.configure(size=10)
        style = ttk.Style(window)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TFrame", background=BACKGROUND)
        style.configure("TLabel", background=BACKGROUND, foreground=TEXT)
        style.configure("TCheckbutton", background=BACKGROUND, foreground=TEXT,
                        padding=(self._px(3), 0))
        style.map("TCheckbutton", background=[("active", BACKGROUND)])
        style.configure("Title.TLabel", font=(family, 18, "bold"), foreground=TEXT)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TButton", background=SURFACE, foreground=TEXT,
                        padding=(self._px(10), self._px(5)), bordercolor=BORDER)
        style.map("TButton", background=[("active", "#e7f1ed"), ("disabled", BACKGROUND)],
                  foreground=[("disabled", "#6a8079")])
        style.configure("Accent.TButton", background=ACCENT, foreground=SURFACE,
                        bordercolor=ACCENT)
        style.map("Accent.TButton", background=[("disabled", "#a5beb6"), ("active", ACCENT_DARK)],
                  foreground=[("disabled", "#203e36"), ("active", SURFACE)])
        style.configure("TNotebook", background=BACKGROUND, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(self._px(15), self._px(6)),
                        background=BACKGROUND, foreground=MUTED)
        style.map("TNotebook.Tab", background=[("selected", SURFACE)],
                  foreground=[("selected", ACCENT_DARK)])
        style.configure("Treeview", rowheight=self._px(31), foreground=TEXT,
                        fieldbackground=SURFACE, background=SURFACE, bordercolor=BORDER)
        style.configure("Treeview.Heading", background="#e2ece8", foreground=TEXT,
                        font=(family, 10, "bold"), padding=(self._px(4), self._px(5)))
        style.map("Treeview.Heading", background=[("active", "#d7e7e0")])
        style.map("Treeview", background=[("selected", ACCENT)],
                  foreground=[("selected", SURFACE)])

    def _px(self, value):
        return round(value * self.dpi_scale)

    def _build(self):
        padding = self._px(18)
        outer = ttk.Frame(self.window, padding=(padding, self._px(14), padding, self._px(10)))
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, self._px(12)))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="二车 · 三车价格监控", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.next_refresh, style="Muted.TLabel").grid(
            row=1, column=1, columnspan=2, sticky="e", pady=(self._px(3), 0))
        ttk.Checkbutton(header, text="每 2 分钟刷新", variable=self.automatic).grid(
            row=0, column=1, padx=(0, self._px(9)))
        self.refresh_button = ttk.Button(header, text="立即刷新", command=self._start_refresh,
                                         style="Accent.TButton")
        self.refresh_button.grid(row=0, column=2)
        tabs = ttk.Notebook(outer)
        tabs.pack(fill="both", expand=True)
        self.tabs = tabs
        self.trend = TrendView(tabs, lambda tier, metric: self.api.trend(tier, metric),
                               self._px, self._open_url, self._show_trend_quotes)
        tabs.add(self.trend, text="趋势图")
        self._build_quotes(tabs)
        self._build_shops(tabs)
        self._build_alerts(tabs)
        self._build_status(tabs)
        ttk.Label(outer, textvariable=self.progress, style="Muted.TLabel").pack(
            fill="x", pady=(self._px(7), 0))

    def _table(self, container, columns):
        panel = ttk.Frame(container)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        view = ttk.Treeview(panel, columns=[column[0] for column in columns],
                            show="headings", selectmode="browse")
        vertical = ttk.Scrollbar(panel, orient="vertical", command=view.yview)
        horizontal = ttk.Scrollbar(panel, orient="horizontal", command=view.xview)
        view.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        view.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        for key, label, width, alignment in columns:
            view.heading(key, text=label)
            minimum = 230 if key == "title" else width
            view.column(key, width=self._px(width), minwidth=self._px(minimum),
                        anchor=alignment, stretch=key in ("title", "url", "message"))
        view.tag_configure("alternate", background="#f2f8f5")
        return view

    def _filter(self, toolbar, variable, choices, width):
        select = ttk.Combobox(toolbar, textvariable=variable, values=choices,
                              width=width, state="readonly")
        select.pack(side="left", padx=(0, self._px(7)))
        variable.trace_add("write", self._render_quotes)

    def _build_quotes(self, tabs):
        page = ttk.Frame(tabs, padding=self._px(10))
        self.quote_page = page
        tabs.add(page, text="报价")
        filters = ttk.Frame(page)
        filters.pack(fill="x", pady=(0, self._px(8)))
        self._filter(filters, self.tier, ("二车", "三车", "全部车次"), 8)
        self._filter(filters, self.source, ("全部来源", "PriceAI", "店铺"), 9)
        self._filter(filters, self.stock, ("全部库存", "有货", "缺货", "库存未知"), 9)
        self._filter(filters, self.trend_filter, (TREND_ALL, *TREND_FILTERS), 15)
        ttk.Label(filters, text="搜索商品或店铺").pack(side="left", padx=(self._px(2), self._px(5)))
        ttk.Entry(filters, textvariable=self.search, width=11).pack(side="left", fill="x", expand=True)
        self.search.trace_add("write", self._render_quotes)
        self.quote_table = self._table(page, QUOTE_COLUMNS)
        self.quote_table.bind("<<TreeviewSelect>>", self._quote_selection)
        self.quote_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self.quote_table.bind("<Return>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self._update_sort_headings()
        tools = ttk.Frame(page)
        tools.pack(fill="x", pady=(self._px(8), 0))
        self.open_quote = ttk.Button(tools, text="打开商品", command=lambda: self._open_row(
            None, self.quote_table, self.quote_rows))
        self.open_quote.pack(side="left", padx=(0, self._px(6)))
        self.open_history = ttk.Button(tools, text="价格历史", command=self._show_history)
        self.open_history.pack(side="left")
        ttk.Label(tools, textvariable=self.quote_count, style="Muted.TLabel").pack(side="right")
        ttk.Label(page, text="曲线比对以最近完成的一轮采样为准。曲线在每个时段只画最低价。",
                  style="Muted.TLabel").pack(fill="x", pady=(self._px(8), self._px(3)))
        details = ttk.Label(page, textvariable=self.quote_trend_detail, justify="left", anchor="nw")
        details.pack(fill="x")
        page.bind("<Configure>", lambda event: details.configure(wraplength=max(200, event.width - self._px(24))))
        self._quote_selection()

    def _show_trend_quotes(self, tier, metric):
        self.setting_quote_filters = True
        try:
            self.tier.set(TIER_NAMES[str(tier)])
            self.trend_filter.set(TREND_ALL)
            self.source.set("全部来源")
            self.stock.set("全部库存")
            self.search.set("")
        finally:
            self.setting_quote_filters = False
        self.sort_column = "hourly_price" if metric == "hourly" else "total_price"
        self.sort_descending = False
        self._update_sort_headings()
        self._render_quotes()
        self.tabs.select(self.quote_page)
        self.quote_table.yview_moveto(0)
        self.quote_table.xview_moveto(0)
        top_rows = self.quote_table.get_children()
        if top_rows:
            self.quote_table.selection_set(top_rows[0])
            self.quote_table.focus(top_rows[0])
        self._quote_selection()

    def _build_shops(self, tabs):
        page = ttk.Frame(tabs, padding=self._px(10))
        tabs.add(page, text="店铺")
        form = ttk.Frame(page)
        form.pack(fill="x", pady=(0, self._px(8)))
        form.columnconfigure(3, weight=1)
        ttk.Label(form, text="店名（可选）").grid(row=0, column=0, sticky="w", padx=(0, self._px(5)))
        ttk.Entry(form, textvariable=self.shop_name, width=16).grid(row=0, column=1, sticky="ew")
        ttk.Label(form, text="店铺网址").grid(row=0, column=2, padx=(self._px(9), self._px(5)))
        url_box = ttk.Entry(form, textvariable=self.shop_url)
        url_box.grid(row=0, column=3, sticky="ew")
        url_box.bind("<Return>", self._add_shop)
        ttk.Button(form, text="添加并采样", command=self._add_shop).grid(
            row=0, column=4, padx=(self._px(7), 0))
        self.shop_table = self._table(page, SHOP_COLUMNS)
        self.shop_table.bind("<<TreeviewSelect>>", self._shop_selection)
        self.shop_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.shop_table, self.shop_rows))
        self.shop_table.bind("<Return>", lambda event: self._open_row(event, self.shop_table, self.shop_rows))
        tools = ttk.Frame(page)
        tools.pack(fill="x", pady=(self._px(8), 0))
        self.open_shop = ttk.Button(tools, text="打开店铺", command=lambda: self._open_row(
            None, self.shop_table, self.shop_rows))
        self.open_shop.pack(side="left", padx=(0, self._px(6)))
        self.toggle_shop = ttk.Button(tools, text="暂停监控", command=self._toggle_shop)
        self.toggle_shop.pack(side="left", padx=(0, self._px(9)))
        self.import_button = ttk.Button(tools, text="从网页文件导入", command=self._choose_shop_file)
        self.import_button.pack(side="right")
        ttk.Label(tools, textvariable=self.shop_import_status, style="Muted.TLabel").pack(side="left")
        self._shop_selection()

    def _build_status(self, tabs):
        page = ttk.Frame(tabs, padding=self._px(10))
        tabs.add(page, text="采样状态")
        self.status_table = self._table(page, STATUS_COLUMNS)
        detail = ttk.Label(page, textvariable=self.status_detail, style="Muted.TLabel", justify="left")
        detail.pack(fill="x", pady=(self._px(8), 0))
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(200, event.width - self._px(24))))
        self.status_table.bind("<<TreeviewSelect>>", self._status_selection)

    def _build_alerts(self, tabs):
        page = ttk.Frame(tabs, padding=self._px(10))
        tabs.add(page, text="提醒记录")
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, self._px(8)))
        select = ttk.Combobox(toolbar, textvariable=self.alert_tier,
                              values=("二车", "三车", "全部车次"), width=8, state="readonly")
        select.pack(side="left", padx=(0, self._px(8)))
        select.bind("<<ComboboxSelected>>", lambda _: self._reload_alerts())
        ttk.Label(toolbar, textvariable=self.alert_summary, style="Muted.TLabel").pack(side="right")
        self.alert_table = self._table(page, ALERT_COLUMNS)
        self.alert_table.bind("<<TreeviewSelect>>", self._alert_selection)
        self.alert_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        self.alert_table.bind("<Return>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        footer = ttk.Frame(page)
        footer.pack(fill="x", pady=(self._px(8), 0))
        self.open_alert = ttk.Button(footer, text="打开商品", command=lambda: self._open_row(
            None, self.alert_table, self.alert_rows))
        self.open_alert.pack(side="left", padx=(0, self._px(9)))
        detail = ttk.Label(footer, textvariable=self.alert_detail, style="Muted.TLabel", justify="left")
        detail.pack(side="left", fill="x", expand=True)
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(180, event.width - self._px(135))))
        self._alert_selection()

    @staticmethod
    def _selected(view, index):
        selected = view.selection()
        return index.get(selected[0]) if selected else None

    @staticmethod
    def _update_table(view, rows, previous_key, key, values):
        top, _ = view.yview()
        left, _ = view.xview()
        view.delete(*view.get_children())
        index = {}
        for offset, row in enumerate(rows):
            tag = ("alternate",) if offset % 2 else ()
            item = view.insert("", "end", values=values(row), tags=tag)
            index[item] = row
            if previous_key is not None and key(row) == previous_key:
                view.selection_set(item)
                view.focus(item)
        view.yview_moveto(top)
        view.xview_moveto(left)
        return index

    def _render_quotes(self, *_):
        if self.setting_quote_filters:
            return
        tier = TIER_VALUES.get(self.tier.get())
        source = self.source.get()
        stock = self.stock.get()
        term = self.search.get().strip().casefold()
        field, required = TREND_FILTERS.get(self.trend_filter.get(), (None, None))
        rows = []
        for row in self.quotes:
            if tier and str(row.get("tier")) != str(tier):
                continue
            if source != "全部来源" and row.get("source") != source:
                continue
            if stock != "全部库存" and _stock_label(row.get("stock")) != stock:
                continue
            if field and row.get(field) is not required:
                continue
            if term and term not in f"{row.get('title', '')} {row.get('shop', '')}".casefold():
                continue
            rows.append(row)
        if self.sort_column in ("total_price", "hourly_price"):
            priced = []
            without_price = []
            for row in rows:
                key = _price_key(row, self.sort_column)
                if key is None:
                    without_price.append(row)
                else:
                    priced.append((key, row))
            priced.sort(key=lambda entry: entry[0], reverse=self.sort_descending)
            rows = [row for _, row in priced] + without_price
        elif self.sort_column == "stock":
            stock_order = {True: 0, False: 1, None: 2}
            rows.sort(key=lambda row: stock_order[row.get("stock")], reverse=self.sort_descending)
        elif self.sort_column == "source_time":
            rows.sort(key=_source_time, reverse=self.sort_descending)
        elif self.sort_column == "trend":
            rows.sort(key=_trend_label, reverse=self.sort_descending)
        else:
            rows.sort(key=lambda row: str(row.get(self.sort_column) or "").casefold(),
                      reverse=self.sort_descending)
        selected = self._selected(self.quote_table, self.quote_rows)
        self.quote_rows = self._update_table(self.quote_table, rows, _quote_key(selected) if selected else None,
                                            _quote_key, self._quote_values)
        self.quote_count.set(f"显示 {len(rows)} / {len(self.quotes)} 条报价")
        self._quote_selection()

    @staticmethod
    def _quote_values(row):
        return (
            TIER_NAMES.get(str(row.get("tier")), "—"),
            row.get("source") or "—", row.get("shop") or "—", row.get("title") or "—",
            _price_label(row, "total_price"), _price_label(row, "hourly_price"),
            _stock_label(row.get("stock")), _trend_label(row), row.get("change") or "—",
            row.get("status") or "—", row.get("checked_at") or "—", _source_time(row) or "—",
        )

    def _sort(self, column):
        self.sort_descending = column == self.sort_column and not self.sort_descending
        self.sort_column = column
        self._update_sort_headings()
        self._render_quotes()

    def _update_sort_headings(self):
        for column, label, _, _ in QUOTE_COLUMNS:
            marker = ""
            if self.sort_column == column:
                marker = " ▾" if self.sort_descending else " ▴"
            self.quote_table.heading(column, text=label + marker,
                                     command=lambda key=column: self._sort(key))

    def _reload_saved(self):
        self.trend.reload()
        self._reload_alerts()
        try:
            self._reload_quotes()
            self._reload_shops()
            selected = self._selected(self.status_table, self.status_rows)
            self.status_rows = self._update_table(self.status_table, self.api.statuses(),
                                                  selected.get("name") if selected else None,
                                                  lambda row: row.get("name"),
                                                  lambda row: (row.get("name") or "—",
                                                               row.get("checked_at") or "—",
                                                               row.get("message") or "—"))
            self._status_selection()
        except Exception as exc:
            self.progress.set(f"读取本地记录失败 · {exc}")

    def _reload_quotes(self):
        self.last_quote_poll = monotonic()
        self.quotes = self.api.latest()
        self._render_quotes()

    def _reload_alerts(self):
        def key(row):
            return (row.get("id"), row.get("checked_at"), row.get("url"),
                    row.get("title"), row.get("reason"))

        def values(row):
            return (row.get("checked_at") or "—", TIER_NAMES.get(str(row.get("tier")), "—"),
                    row.get("source") or "—", row.get("shop") or "—", row.get("title") or "—",
                    _price_label({"price": row.get("price"), "currency": row.get("currency") or "CNY"}),
                    row.get("reason") or "—", row.get("delivery") or "—")

        try:
            rows = self.api.alerts(TIER_VALUES.get(self.alert_tier.get()))
        except Exception as exc:
            self.alert_summary.set(f"读取提醒失败 · {exc}")
            rows = []
        else:
            self.alert_summary.set(f"共 {len(rows)} 条提醒" if rows else "暂无提醒记录")
        selected = self._selected(self.alert_table, self.alert_rows)
        self.alert_rows = self._update_table(self.alert_table, rows, key(selected) if selected else None,
                                            key, values)
        self._alert_selection()

    def _reload_shops(self):
        selected = self._selected(self.shop_table, self.shop_rows)
        self.shop_rows = self._update_table(
            self.shop_table, self.api.shops(), selected.get("url") if selected else None,
            lambda row: row.get("url"),
            lambda row: (row.get("name") or "—", row.get("url") or "—",
                         "监控中" if row.get("enabled") else "已暂停", row.get("origin") or "—"))
        self._shop_selection()

    def _add_shop(self, _=None):
        url = self.shop_url.get().strip()
        if url and "://" not in url:
            url = "https://" + url
        try:
            host = _public_url(url)
            self.api.set_shop(self.shop_name.get().strip() or host, url, enabled=True)
            self._reload_shops()
        except Exception as exc:
            messagebox.showerror("添加店铺失败", str(exc), parent=self.window)
            return
        self.shop_name.set("")
        self.shop_url.set("")
        self._start_refresh(queue_if_busy=True)

    def _toggle_shop(self):
        row = self._selected(self.shop_table, self.shop_rows)
        if not row:
            return
        enable = not row.get("enabled")
        try:
            self.api.toggle_shop(row["url"], enable)
            self._reload_shops()
            self._reload_quotes()
        except Exception as exc:
            messagebox.showerror("更新监控状态失败", str(exc), parent=self.window)
            return
        if enable:
            self._start_refresh(queue_if_busy=True)

    def _choose_shop_file(self):
        path = filedialog.askopenfilename(
            parent=self.window, title="选择已保存的 PriceAI 商品网页",
            filetypes=(("网页文件", ("*.html", "*.htm")),),
        )
        if path:
            self.import_button.configure(state="disabled", text="导入中…")
            self.shop_import_status.set("正在读取网页文件…")
            Thread(target=self._import_worker, args=(path,), daemon=True).start()

    def _import_worker(self, path):
        try:
            count = self.api.import_shops(path)
        except Exception as exc:
            self.events.put(("import_error", str(exc)))
        else:
            self.events.put(("imported", count))

    def _finish_import(self, kind, result):
        self.import_button.configure(state="normal", text="从网页文件导入")
        if kind == "import_error":
            self.shop_import_status.set("导入失败")
            messagebox.showerror("导入店铺失败", result, parent=self.window)
            return
        try:
            self._reload_shops()
        except Exception as exc:
            self.shop_import_status.set(f"已导入 {result} 家新店铺，列表读取失败")
            messagebox.showerror("读取店铺失败", str(exc), parent=self.window)
        else:
            self.shop_import_status.set(f"已导入 {result} 家新店铺，已安排采样")
        self._start_refresh(queue_if_busy=True)

    def _quote_selection(self, _=None):
        row = self._selected(self.quote_table, self.quote_rows)
        self.open_quote.configure(state="normal" if row and row.get("url") else "disabled")
        self.open_history.configure(state="normal" if row else "disabled")
        if not row:
            self.quote_trend_detail.set("选择一条报价可查看总价与小时价的比对原因。")
            return
        total = _trend_detail(row, "总价", "trend_total", "trend_reason")
        hourly = _trend_detail(row, "小时价", "trend_hourly", "trend_hourly_reason")
        self.quote_trend_detail.set(f"{total}\n{hourly}")

    def _shop_selection(self, _=None):
        row = self._selected(self.shop_table, self.shop_rows)
        self.open_shop.configure(state="normal" if row and row.get("url") else "disabled")
        self.toggle_shop.configure(state="normal" if row else "disabled",
                                   text="恢复监控" if row and not row.get("enabled") else "暂停监控")

    def _status_selection(self, _=None):
        row = self._selected(self.status_table, self.status_rows)
        self.status_detail.set(row.get("message", "") if row else "")

    def _alert_selection(self, _=None):
        row = self._selected(self.alert_table, self.alert_rows)
        self.open_alert.configure(state="normal" if row and row.get("url") else "disabled")
        detail = " · ".join(row[key] for key in ("reason", "delivery") if row.get(key)) if row else ""
        self.alert_detail.set(detail)

    def _open_row(self, event, table, index):
        if event and event.type == tk.EventType.ButtonPress:
            row = index.get(table.identify_row(event.y))
        else:
            row = self._selected(table, index)
        if not row or not row.get("url"):
            return
        self._open_url(row["url"])

    def _open_url(self, url):
        try:
            _public_url(url)
            if not webbrowser.open_new_tab(url):
                raise OSError("系统没有打开浏览器，可以复制以下网址。\n" + url)
        except (ValueError, OSError, webbrowser.Error) as exc:
            messagebox.showerror("打开网址失败", str(exc), parent=self.window)

    def _show_history(self):
        row = self._selected(self.quote_table, self.quote_rows)
        if not row:
            return
        try:
            samples = self.api.history(row)
        except Exception as exc:
            messagebox.showerror("读取价格历史失败", str(exc), parent=self.window)
            return
        dialog = tk.Toplevel(self.window)
        dialog.title("价格历史")
        dialog.configure(background=BACKGROUND)
        dialog.transient(self.window)
        dialog.minsize(self._px(645), self._px(280))
        dialog.geometry(f"{self._px(690)}x{self._px(430)}")
        area = ttk.Frame(dialog, padding=self._px(15))
        area.pack(fill="both", expand=True)
        ttk.Label(area, text=row.get("title") or "商品", wraplength=self._px(610),
                  justify="left").pack(anchor="w")
        source = row.get("source") or ""
        shop = row.get("shop") or ""
        ttk.Label(area, text=f"{source} · {shop}   共 {len(samples)} 条记录",
                  style="Muted.TLabel").pack(anchor="w", pady=(self._px(4), self._px(9)))
        history = self._table(area, HISTORY_COLUMNS)
        for index, sample in enumerate(sorted(samples, key=lambda sample: sample.get("checked_at") or "", reverse=True)):
            tags = ("alternate",) if index % 2 else ()
            history.insert("", "end", tags=tags, values=(sample.get("checked_at") or "—",
                           _history_total(sample), _price_label(sample, "hourly_price"),
                           _stock_label(sample.get("stock"))))
        dialog.bind("<Escape>", lambda _: dialog.destroy())

    def _start_refresh(self, queue_if_busy=False):
        if self.refreshing:
            self.refresh_requested = self.refresh_requested or queue_if_busy
            return
        self.refreshing = True
        self.refresh_requested = False
        self.last_started = monotonic()
        self.refresh_button.configure(state="disabled", text="采样中…")
        self.progress.set("正在采样…")
        Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        try:
            self.api.refresh(lambda message: self.events.put(("report", str(message))))
        except Exception as exc:
            self.events.put(("done", f"采样遇到错误 · {exc}"))
        else:
            self.events.put(("done", "本轮采样结束"))

    def _tick(self):
        try:
            while True:
                kind, message = self.events.get_nowait()
                if kind in ("import_error", "imported"):
                    self._finish_import(kind, message)
                    continue
                self.progress.set(message)
                if kind == "done":
                    self.refreshing = False
                    self.refresh_button.configure(state="normal", text="立即刷新")
                    self._reload_saved()
                    if self.refresh_requested:
                        self._start_refresh()
        except Empty:
            pass
        # Countdown prices can change while the list is open even when networking is paused.
        if self.quote_table.winfo_ismapped() and self.last_quote_poll is not None:
            if monotonic() - self.last_quote_poll >= REFRESH_SECONDS:
                try:
                    self._reload_quotes()
                except Exception as exc:
                    self.progress.set(f"读取本地报价失败 · {exc}")
        if self.refreshing:
            self.next_refresh.set("正在采样")
        elif not self.automatic.get():
            self.next_refresh.set("自动刷新已暂停")
        elif self.last_started is not None:
            remaining = REFRESH_SECONDS - (monotonic() - self.last_started)
            if remaining <= 0:
                self._start_refresh()
            else:
                next_time = datetime.now(BEIJING) + timedelta(seconds=remaining)
                self.next_refresh.set(f"下次刷新 {next_time:%H:%M:%S}")
        self.window.after(200, self._tick)


def run(api):
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    window = tk.Tk()
    DesktopMonitor(window, api)
    window.mainloop()
