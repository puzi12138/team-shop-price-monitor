import ctypes
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import ceil
from queue import Empty, Queue
import sys
from threading import Thread
from time import monotonic
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk
from urllib.parse import urlsplit
import webbrowser

from market_metrics import REFRESH_SECONDS
from price_history_view import PriceHistoryView
from trend_view import TrendView


BEIJING = timezone(timedelta(hours=8))
BACKGROUND = "#eef2f7"
SURFACE = "#ffffff"
TEXT = "#172334"
MUTED = "#5c6f82"
ACCENT = "#0f766e"
ACCENT_DARK = "#115e59"
BORDER = "#dde4ec"
QUIET = "#f7f9fc"
HEADER = "#16303d"
HEADER_MUTED = "#b6c9d4"
HEADER_ACTION = "#294653"
AVAILABLE = "#0f766e"
UNAVAILABLE = "#68798b"
ERROR = "#b4234d"
ALL_TIERS = "全部车次"
TIER_VALUES = {"头车": 1, "二车": 2, "三车": 3}
TIER_NAMES = {str(tier): name for name, tier in TIER_VALUES.items()}
TREND_ALL = "全部报价"
TREND_FILTERS = {
    "参与总价曲线": ("trend_total", True),
    "参与小时价曲线": ("trend_hourly", True),
    "未计入总价": ("trend_total", False),
}
REMAINING_ALL = "剩余时长不限"
REMAINING_FILTERS = {
    "剩余 ≤ 3 小时": 3,
    "剩余 ≤ 6 小时": 6,
    "剩余 ≤ 10 小时": 10,
    "剩余 ≤ 24 小时": 24,
}

QUOTE_COLUMNS = (
    ("tier", "车次", 56, "center"),
    ("shop", "店铺", 116, "w"),
    ("title", "商品", 290, "w"),
    ("total_price", "总价", 86, "e"),
    ("hourly_price", "每小时估价", 100, "e"),
    ("stock", "库存", 84, "center"),
    ("source", "来源", 74, "center"),
    ("trend", "曲线比对", 98, "center"),
    ("status", "状态", 138, "w"),
    ("change", "变动", 82, "center"),
    ("checked_at", "采样时间（北京）", 157, "center"),
    ("source_time", "PriceAI 记录（北京）", 167, "center"),
)
COMPACT_QUOTE_FIRST = ("tier", "total_price", "hourly_price", "stock", "title", "shop")
COMPACT_QUOTE_COLUMNS = COMPACT_QUOTE_FIRST + tuple(
    key for key, _, _, _ in QUOTE_COLUMNS if key not in COMPACT_QUOTE_FIRST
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
    ("checked_at", "时间（北京）", 148, "center"),
    ("tier", "车次", 52, "center"),
    ("price", "总价", 76, "e"),
    ("delivery", "通知状态", 117, "w"),
    ("title", "商品", 252, "w"),
    ("shop", "店铺", 96, "w"),
    ("reason", "原因", 113, "w"),
    ("source", "来源", 60, "center"),
)


def _stock_label(stock):
    if stock is True:
        return "有货"
    if stock is False:
        return "缺货"
    return "库存未知"


def _stock_badge(stock):
    glyph = "●" if stock is True else "○" if stock is False else "·"
    return f"{glyph} {_stock_label(stock)}"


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
        self.quote_round = None
        self.quotes = []
        self.quote_rows = {}
        self.shop_rows = {}
        self.status_rows = {}
        self.alert_rows = {}
        self.sort_column = "total_price"
        self.sort_descending = False
        self.automatic = tk.BooleanVar(window, value=True)
        self.tier = tk.StringVar(window, value=ALL_TIERS)
        self.alert_tier = tk.StringVar(window, value=ALL_TIERS)
        self.source = tk.StringVar(window, value="全部来源")
        self.stock = tk.StringVar(window, value="全部库存")
        self.remaining = tk.StringVar(window, value=REMAINING_ALL)
        self.trend_filter = tk.StringVar(window, value=TREND_ALL)
        self.search = tk.StringVar(window)
        self.shop_name = tk.StringVar(window)
        self.shop_url = tk.StringVar(window)
        self.shop_import_status = tk.StringVar(window)
        self.quote_count = tk.StringVar(window)
        self.quote_selected_title = tk.StringVar(window)
        self.quote_trend_detail = tk.StringVar(window)
        self.next_refresh = tk.StringVar(window, value="等待首次采样")
        self.progress = tk.StringVar(window, value="正在读取本地记录")
        self.status_detail = tk.StringVar(window)
        self.alert_detail = tk.StringVar(window)
        self.alert_summary = tk.StringVar(window)
        self.alert_threshold = tk.StringVar(window, value="15.00")
        self.alert_enabled = tk.BooleanVar(window, value=True)
        self.alert_inclusive = tk.BooleanVar(window, value=False)
        self.alert_rule_text = tk.StringVar(window, value="提醒设置")
        self.alert_settings_status = tk.StringVar(window, value="下一轮采样生效 · 适用于三个车次的确认有货报价")
        self.alert_settings_busy = False
        self._style()
        self._build()
        self._load_alert_preferences()
        self._reload_saved()
        if self.progress.get() == "正在读取本地记录":
            self.progress.set("等待首次采样")
        self.window.after(150, self._start_refresh)
        self.window.after(200, self._tick)

    def _style(self):
        window = self.window
        window.title("头车 · 二车 · 三车价格监控")
        window.configure(background=BACKGROUND)
        self.dpi_scale = max(1, window.winfo_fpixels("1i") / 96)
        available_width = window.winfo_screenwidth()
        available_height = window.winfo_screenheight()
        window.minsize(min(self._px(650), int(available_width * .96)),
                       min(self._px(540), int(available_height * .87)))
        width = min(self._px(1360), int(available_width * .94))
        height = min(self._px(820), int(available_height * .87))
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
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("CardBorder.TFrame", background=BORDER)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED)
        style.configure("TCheckbutton", background=SURFACE, foreground=TEXT,
                        padding=(self._px(3), 0))
        style.map("TCheckbutton", background=[("active", SURFACE)], indicatorcolor=[("selected", "#b0e5df")])
        style.configure("Header.TFrame", background=HEADER)
        style.configure("Title.TLabel", background=HEADER, font=(family, 20, "bold"), foreground=SURFACE)
        style.configure("HeaderMuted.TLabel", background=HEADER, foreground=HEADER_MUTED,
                        font=(family, 9))
        style.configure("Header.TCheckbutton", background=HEADER, foreground=SURFACE, padding=0)
        style.map("Header.TCheckbutton", background=[("active", HEADER)],
                  foreground=[("active", SURFACE)], indicatorcolor=[("selected", "#b4eadb")])
        style.configure("Header.TButton", background=HEADER_ACTION, foreground=SURFACE, bordercolor=HEADER_ACTION,
                        lightcolor=HEADER_ACTION, darkcolor=HEADER_ACTION)
        style.map("Header.TButton", background=[("active", "#365867")],
                  foreground=[("active", SURFACE)], bordercolor=[("focus", "#80d7cb")])
        style.configure("Section.TLabel", background=SURFACE, font=(family, 11, "bold"), foreground=TEXT)
        style.configure("CardError.TLabel", background=SURFACE, foreground=ERROR)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TButton", background=SURFACE, foreground=TEXT,
                        padding=(self._px(12), self._px(6)), bordercolor=BORDER, relief="flat",
                        lightcolor=SURFACE, darkcolor=SURFACE)
        style.map("TButton", background=[("disabled", QUIET), ("active", "#e6f3f1")],
                  foreground=[("disabled", "#78868e")], bordercolor=[("focus", ACCENT)])
        style.configure("Accent.TButton", background=ACCENT, foreground=SURFACE,
                        bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)
        style.map("Accent.TButton", background=[("disabled", "#d8eae8"), ("active", ACCENT_DARK)],
                  foreground=[("disabled", "#375951"), ("active", SURFACE)],
                  bordercolor=[("disabled", "#d8eae8"), ("focus", ACCENT_DARK)])
        style.configure("TCombobox", fieldbackground=SURFACE, foreground=TEXT,
                        bordercolor=BORDER, arrowcolor=MUTED, padding=(self._px(5), self._px(4)))
        style.map("TCombobox", fieldbackground=[("readonly", SURFACE)],
                  foreground=[("readonly", TEXT)], selectbackground=[("readonly", SURFACE)],
                  selectforeground=[("readonly", TEXT)], bordercolor=[("focus", ACCENT)])
        style.configure("TEntry", fieldbackground=SURFACE, foreground=TEXT, bordercolor=BORDER,
                        padding=(self._px(5), self._px(4)))
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        style.configure("TNotebook", background=BACKGROUND, borderwidth=0, bordercolor=BORDER,
                        lightcolor=BACKGROUND, darkcolor=BACKGROUND, relief="flat")
        style.configure("TNotebook.Tab", padding=(self._px(13), self._px(8)), font=(family, 10, "bold"),
                        background=BACKGROUND, foreground=MUTED, bordercolor=BACKGROUND,
                        lightcolor=BACKGROUND, darkcolor=BACKGROUND)
        style.map("TNotebook.Tab", background=[("selected", "#deeeeb"), ("active", "#e1e9ed")],
                  foreground=[("selected", ACCENT_DARK), ("active", TEXT)],
                  bordercolor=[("selected", "#cddfdb")], lightcolor=[("selected", "#deeeeb")],
                  darkcolor=[("selected", "#deeeeb")])
        style.configure("Treeview", rowheight=self._px(34), foreground=TEXT,
                        fieldbackground=SURFACE, background=SURFACE, bordercolor=BORDER)
        style.configure("Treeview.Heading", background="#eaf0f3", foreground=TEXT, relief="flat",
                        font=(family, 10, "bold"), padding=(self._px(7), self._px(8)),
                        bordercolor=BORDER, lightcolor="#eaf0f3", darkcolor="#eaf0f3")
        style.configure("Compact.Treeview", rowheight=self._px(28))
        style.configure("Compact.Treeview.Heading", padding=(self._px(7), self._px(5)))
        style.map("Treeview.Heading", background=[("active", "#dae9ea")])
        style.map("Treeview", background=[("selected", "#d7efeb")], foreground=[("selected", "#123d39")])
        for scrollbar in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(scrollbar, background="#d5e1e6", troughcolor=QUIET, bordercolor=BORDER,
                            arrowcolor=MUTED, arrowsize=self._px(12), relief="flat")

    def _px(self, value):
        return round(value * self.dpi_scale)

    def _build(self):
        px = self._px
        outer = ttk.Frame(self.window, padding=(px(18), px(14), px(18), px(9)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        header = ttk.Frame(outer, style="Header.TFrame", padding=(px(15), px(10), px(13), px(10)))
        header.grid(row=0, column=0, sticky="ew", pady=(0, px(10)))
        header.columnconfigure(0, weight=1)
        brand = ttk.Frame(header, style="Header.TFrame")
        brand.grid(row=0, column=0, sticky="w")
        mark = tk.Canvas(brand, width=px(35), height=px(35), background=ACCENT_DARK,
                         highlightthickness=0, borderwidth=0, takefocus=False)
        mark.pack(side="left", padx=(0, px(10)))
        points = ((7, 25), (14, 17), (21, 21), (28, 10))
        mark.create_line(*(px(coordinate) for point in points for coordinate in point),
                         fill="#b4eadb", width=px(2), capstyle="round", joinstyle="round")
        for x, y in points:
            mark.create_oval(px(x - 2), px(y - 2), px(x + 2), px(y + 2), fill=SURFACE, width=0)
        ttk.Label(brand, text="价格监控", style="Title.TLabel").pack(side="left")
        actions = ttk.Frame(header, style="Header.TFrame")
        actions.grid(row=0, column=1, sticky="e")
        schedule = ttk.Frame(actions, style="Header.TFrame")
        schedule.pack(side="left", padx=(0, px(16)))
        ttk.Checkbutton(schedule, text=f"每 {REFRESH_SECONDS // 60} 分钟刷新", variable=self.automatic,
                        style="Header.TCheckbutton").pack(anchor="w")
        ttk.Label(schedule, textvariable=self.next_refresh, style="HeaderMuted.TLabel", width=18).pack(anchor="w")
        self.alert_rule_button = ttk.Button(actions, textvariable=self.alert_rule_text,
                                            command=self._focus_alert_settings, style="Header.TButton", width=15)
        self.alert_rule_button.pack(side="left", padx=(0, px(8)))
        self.refresh_button = ttk.Button(actions, text="立即刷新", command=self._start_refresh,
                                         style="Accent.TButton", width=9)
        self.refresh_button.pack(side="left")

        def arrange_header(event):
            narrow = event.width < brand.winfo_reqwidth() + actions.winfo_reqwidth() + px(46)
            row = int(narrow)
            if int(actions.grid_info()["row"]) != row:
                actions.grid_configure(row=row, column=0 if narrow else 1, columnspan=2 if narrow else 1,
                                       sticky="w" if narrow else "e", pady=(px(8), 0) if narrow else 0)

        header.bind("<Configure>", arrange_header)
        tabs = ttk.Notebook(outer)
        tabs.grid(row=1, column=0, sticky="nsew")
        self.tabs = tabs
        self.trend = TrendView(tabs, lambda tier, metric: self.api.trend(tier, metric),
                               self._px, self._open_url, self._show_trend_quotes)
        tabs.add(self.trend, text="趋势图")
        self._build_quotes(tabs)
        self.history_page = PriceHistoryView(tabs, self.api, self._px, self._open_url)
        tabs.add(self.history_page, text="本地历史")
        self._build_alerts(tabs)
        self._build_shops(tabs)
        self._build_status(tabs)
        tabs.bind("<<NotebookTabChanged>>", self._tab_changed)
        footer = ttk.Frame(outer, style="Card.TFrame", padding=(px(9), px(5), px(9), px(5)))
        footer.grid(row=2, column=0, sticky="ew", pady=(px(5), 0))
        dot_size = px(7)
        self.activity = tk.Canvas(footer, width=dot_size, height=dot_size, background=SURFACE,
                                  highlightthickness=0, borderwidth=0, takefocus=False)
        self.activity.pack(side="left", padx=(0, px(8)))
        self.activity_dot = self.activity.create_oval(0, 0, dot_size - 1, dot_size - 1, fill=MUTED, width=0)
        progress = ttk.Label(footer, textvariable=self.progress, style="CardMuted.TLabel")
        progress.pack(side="left", fill="x", expand=True)
        footer.bind("<Configure>", lambda event: progress.configure(wraplength=max(180, event.width - px(33))))

    def _table(self, container, columns):
        panel = ttk.Frame(container, style="CardBorder.TFrame", padding=1)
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
            view.heading(key, text=label, anchor=alignment)
            minimum = 166 if key == "title" else width
            view.column(key, width=self._px(width), minwidth=self._px(minimum),
                        anchor=alignment, stretch=key in ("title", "url", "message"))
        view.tag_configure("alternate", background=QUIET)
        view.tag_configure("available", foreground=AVAILABLE)
        view.tag_configure("unconfirmed", foreground=UNAVAILABLE)
        return view

    def _filter(self, toolbar, variable, choices, width, column):
        select = ttk.Combobox(toolbar, textvariable=variable, values=choices,
                              width=width, state="readonly")
        select.grid(row=0, column=column, sticky="ew", padx=(0, self._px(7)))
        variable.trace_add("write", self._render_quotes)
        return select

    def _build_quotes(self, tabs):
        px = self._px
        page = ttk.Frame(tabs, padding=px(12))
        self.quote_page = page
        tabs.add(page, text="本轮报价")
        filters = ttk.Frame(page, style="Card.TFrame", padding=px(10))
        filters.pack(fill="x", pady=(0, px(8)))
        filters.columnconfigure(5, weight=1)
        controls = (
            self._filter(filters, self.tier, (ALL_TIERS, *TIER_VALUES), 8, 0),
            self._filter(filters, self.source, ("全部来源", "PriceAI", "店铺"), 8, 1),
            self._filter(filters, self.stock, ("全部库存", "有货", "缺货", "库存未知"), 9, 2),
            self._filter(filters, self.remaining, (REMAINING_ALL, *REMAINING_FILTERS), 13, 3),
            self._filter(filters, self.trend_filter, (TREND_ALL, *TREND_FILTERS), 13, 4),
        )
        search_group = ttk.Frame(filters, style="Card.TFrame")
        search_group.grid(row=0, column=5, sticky="ew")
        ttk.Label(search_group, text="搜索", style="CardMuted.TLabel").pack(side="left", padx=(0, px(6)))
        ttk.Entry(search_group, textvariable=self.search, width=14).pack(side="left", fill="x", expand=True)

        def arrange_filters(event):
            control_width = sum(control.winfo_reqwidth() + px(7) for control in controls)
            narrow = event.width < control_width + search_group.winfo_reqwidth() + px(20)
            if int(search_group.grid_info()["row"]) != int(narrow):
                search_group.grid_configure(row=int(narrow), column=0 if narrow else 5,
                                            columnspan=6 if narrow else 1, pady=(px(7), 0) if narrow else 0)

        filters.bind("<Configure>", arrange_filters)
        self.search.trace_add("write", self._render_quotes)
        detail_card = ttk.Frame(page, style="Card.TFrame", padding=(px(11), px(8)))
        detail_card.pack(side="bottom", fill="x", pady=(px(8), 0))
        tools = ttk.Frame(page)
        tools.pack(side="bottom", fill="x", pady=(px(8), 0))
        self.open_quote = ttk.Button(tools, text="打开商品", command=lambda: self._open_row(
            None, self.quote_table, self.quote_rows), style="Accent.TButton")
        self.open_quote.pack(side="left", padx=(0, px(6)))
        self.open_history = ttk.Button(tools, text="价格历史", command=self._show_history)
        self.open_history.pack(side="left")
        ttk.Label(tools, textvariable=self.quote_count, style="Muted.TLabel").pack(side="right")
        title = ttk.Label(detail_card, textvariable=self.quote_selected_title, justify="left",
                          style="Section.TLabel")
        title.pack(fill="x", pady=(0, px(3)))
        details = ttk.Label(detail_card, textvariable=self.quote_trend_detail, justify="left", anchor="nw",
                            style="CardMuted.TLabel")
        details.pack(fill="x")

        def fit_details(event):
            width = max(180, event.width - px(22))
            title.configure(wraplength=width)
            details.configure(wraplength=width)

        detail_card.bind("<Configure>", fit_details)
        self.quote_table = self._table(page, QUOTE_COLUMNS)
        self.quote_table.column("title", stretch=False)
        self.quote_table.bind("<Configure>", self._fit_quote_columns)
        self.quote_table.bind("<<TreeviewSelect>>", self._quote_selection)
        self.quote_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self.quote_table.bind("<Return>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self._update_sort_headings()
        self._quote_selection()

    def _fit_quote_columns(self, event):
        table = self.quote_table
        visible_fields = ("tier", "shop", "total_price", "hourly_price", "stock")
        fixed = sum(table.column(key, "width") for key in visible_fields)
        available = event.width - fixed - self._px(6)
        compact = available < self._px(166)
        columns = COMPACT_QUOTE_COLUMNS if compact else ("#all",)
        if tuple(table.cget("displaycolumns")) != columns:
            table.configure(displaycolumns=columns, style="Compact.Treeview" if compact else "Treeview")
            table.xview_moveto(0)
        title_width = self._px(166) if compact else min(self._px(290), available)
        if table.column("title", "width") != title_width:
            table.column("title", width=title_width)

    def _show_trend_quotes(self, tier, metric):
        self.setting_quote_filters = True
        try:
            self.tier.set(TIER_NAMES.get(str(tier), ALL_TIERS))
            self.trend_filter.set(TREND_ALL)
            self.source.set("全部来源")
            self.stock.set("全部库存")
            self.remaining.set(REMAINING_ALL)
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
        page = ttk.Frame(tabs, padding=self._px(12))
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
        ttk.Button(form, text="添加并采样", command=self._add_shop, style="Accent.TButton").grid(
            row=0, column=4, padx=(self._px(7), 0))
        tools = ttk.Frame(page)
        tools.pack(side="bottom", fill="x", pady=(self._px(8), 0))
        self.open_shop = ttk.Button(tools, text="打开店铺", command=lambda: self._open_row(
            None, self.shop_table, self.shop_rows))
        self.open_shop.pack(side="left", padx=(0, self._px(6)))
        self.toggle_shop = ttk.Button(tools, text="暂停监控", command=self._toggle_shop)
        self.toggle_shop.pack(side="left", padx=(0, self._px(9)))
        self.import_button = ttk.Button(tools, text="从网页文件导入", command=self._choose_shop_file)
        self.import_button.pack(side="right")
        ttk.Label(tools, textvariable=self.shop_import_status, style="Muted.TLabel").pack(side="left")
        self.shop_table = self._table(page, SHOP_COLUMNS)
        self.shop_table.bind("<<TreeviewSelect>>", self._shop_selection)
        self.shop_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.shop_table, self.shop_rows))
        self.shop_table.bind("<Return>", lambda event: self._open_row(event, self.shop_table, self.shop_rows))
        self._shop_selection()

    def _build_status(self, tabs):
        page = ttk.Frame(tabs, padding=self._px(12))
        tabs.add(page, text="采样状态")
        detail = ttk.Label(page, textvariable=self.status_detail, style="Muted.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(self._px(8), 0))
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(200, event.width - self._px(24))))
        self.status_table = self._table(page, STATUS_COLUMNS)
        self.status_table.bind("<<TreeviewSelect>>", self._status_selection)

    def _build_alerts(self, tabs):
        px = self._px
        page = ttk.Frame(tabs, padding=px(12))
        self.alert_page = page
        tabs.add(page, text="到价提醒")
        settings = ttk.Frame(page, style="Card.TFrame", padding=(px(13), px(9)))
        settings.pack(fill="x", pady=(0, px(10)))
        ttk.Label(settings, text="Windows 到价通知", style="Section.TLabel").pack(anchor="w")
        controls = ttk.Frame(settings, style="Card.TFrame")
        controls.pack(fill="x", pady=(px(5), px(5)))
        self.alert_enable_check = ttk.Checkbutton(controls, text="启用通知", variable=self.alert_enabled)
        self.alert_enable_check.pack(side="left", padx=(0, px(14)))
        ttk.Label(controls, text="目标总价  ¥", style="Card.TLabel").pack(side="left", padx=(0, px(5)))
        self.alert_threshold_entry = ttk.Entry(controls, textvariable=self.alert_threshold,
                                               width=13, justify="right")
        self.alert_threshold_entry.pack(side="left", padx=(0, px(9)))
        self.alert_threshold_entry.bind("<Return>", self._save_alert_preferences)
        self.alert_inclusive_check = ttk.Checkbutton(controls, text="含等于目标价", variable=self.alert_inclusive)
        self.alert_inclusive_check.pack(side="left", padx=(0, px(10)))
        self.save_alert_preferences = ttk.Button(controls, text="保存设置", command=self._save_alert_preferences,
                                                 style="Accent.TButton")
        self.save_alert_preferences.pack(side="left")
        self.alert_settings_note = ttk.Label(settings, textvariable=self.alert_settings_status,
                                             style="CardMuted.TLabel")
        self.alert_settings_note.pack(anchor="w")
        settings.bind("<Configure>", lambda event: self.alert_settings_note.configure(
            wraplength=max(px(160), event.width - px(26))))
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, px(8)))
        select = ttk.Combobox(toolbar, textvariable=self.alert_tier,
                              values=("头车", "二车", "三车", ALL_TIERS), width=8, state="readonly")
        select.pack(side="left", padx=(0, self._px(8)))
        select.bind("<<ComboboxSelected>>", lambda _: self._reload_alerts())
        ttk.Label(toolbar, textvariable=self.alert_summary, style="Muted.TLabel").pack(side="right")
        footer = ttk.Frame(page)
        footer.pack(side="bottom", fill="x", pady=(self._px(8), 0))
        self.open_alert = ttk.Button(footer, text="打开商品", command=lambda: self._open_row(
            None, self.alert_table, self.alert_rows))
        self.open_alert.pack(side="left", padx=(0, self._px(9)))
        detail = ttk.Label(footer, textvariable=self.alert_detail, style="Muted.TLabel", justify="left")
        detail.pack(side="left", fill="x", expand=True)
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(180, event.width - self._px(135))))
        self.alert_table = self._table(page, ALERT_COLUMNS)
        self.alert_table.bind("<<TreeviewSelect>>", self._alert_selection)
        self.alert_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        self.alert_table.bind("<Return>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        self._alert_selection()

    def _focus_alert_settings(self):
        self.tabs.select(self.alert_page)
        self.alert_threshold_entry.focus_set()
        self.alert_threshold_entry.selection_range(0, tk.END)

    def _load_alert_preferences(self):
        try:
            preferences = self.api.alert_preferences()
        except Exception as exc:
            self._alert_settings_message(f"读取提醒设置失败 · {exc}", error=True)
        else:
            self._display_alert_preferences(preferences)

    def _display_alert_preferences(self, preferences):
        enabled = preferences["enabled"]
        inclusive = preferences["inclusive"]
        price = preferences["threshold"]
        self.alert_enabled.set(enabled)
        self.alert_inclusive.set(inclusive)
        self.alert_threshold.set(price)
        if not enabled:
            text = "提醒已暂停"
        elif len(price) > 7:
            text = "提醒已开启"
        else:
            operator = "≤" if inclusive else "<"
            text = f"提醒 {operator} ¥{price}"
        self.alert_rule_text.set(text)

    def _alert_settings_message(self, text, *, error=False):
        self.alert_settings_status.set(text)
        self.alert_settings_note.configure(style="CardError.TLabel" if error else "CardMuted.TLabel")

    def _save_alert_preferences(self, _=None):
        if self.alert_settings_busy:
            return
        threshold, inclusive, enabled = self.alert_threshold.get(), self.alert_inclusive.get(), self.alert_enabled.get()
        self.alert_settings_busy = True
        self._set_alert_input_state("disabled")
        self._alert_settings_message("正在保存通知设置…")
        Thread(target=self._save_alert_preferences_worker, args=(threshold, inclusive, enabled), daemon=True).start()

    def _save_alert_preferences_worker(self, threshold, inclusive, enabled):
        try:
            preferences = self.api.set_alert_preferences(threshold, inclusive=inclusive, enabled=enabled)
        except Exception as exc:
            self.events.put(("alert_settings_error", str(exc)))
        else:
            self.events.put(("alert_settings_saved", preferences))

    def _set_alert_input_state(self, state):
        for widget in (self.alert_enable_check, self.alert_inclusive_check, self.alert_threshold_entry,
                       self.save_alert_preferences):
            widget.configure(state=state)

    def _finish_alert_preferences(self, kind, result):
        self.alert_settings_busy = False
        self._set_alert_input_state("normal")
        if kind == "alert_settings_error":
            self._alert_settings_message(f"保存失败 · {result}", error=True)
            return
        self._display_alert_preferences(result)
        self._alert_settings_message("已保存 · 下一轮采样生效" if result["enabled"] else "已保存 · Windows 到价通知已暂停")
        self._reload_alerts()

    @staticmethod
    def _selected(view, index):
        selected = view.selection()
        return index.get(selected[0]) if selected else None

    @staticmethod
    def _update_table(view, rows, previous_key, key, values, row_tag=None):
        top, _ = view.yview()
        left, _ = view.xview()
        view.delete(*view.get_children())
        index = {}
        for offset, row in enumerate(rows):
            tags = ("alternate",) if offset % 2 else ()
            if row_tag:
                tags += (row_tag(row),)
            item = view.insert("", "end", values=values(row), tags=tags)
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
        hour_limit = REMAINING_FILTERS.get(self.remaining.get())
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
            if hour_limit is not None:
                remaining = _price_number(row, "remaining_hours")
                if remaining is None or not 0 < remaining <= hour_limit:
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
                                            _quote_key, self._quote_values,
                                            lambda row: "available" if row.get("stock") is True else "unconfirmed")
        stamp = self.quote_round and self.quote_round.get("started_at")
        batch_time = datetime.fromtimestamp(stamp, BEIJING).strftime("%m-%d %H:%M:%S") if stamp else ""
        self.quote_count.set(f"本轮 {batch_time}  ·  显示 {len(rows)} / {len(self.quotes)} 条" if stamp
                             else "等待本轮报价")
        self._quote_selection()

    @staticmethod
    def _quote_values(row):
        return (
            TIER_NAMES.get(str(row.get("tier")), "—"),
            row.get("shop") or "—", row.get("title") or "—",
            _price_label(row, "total_price"), _price_label(row, "hourly_price"),
            _stock_badge(row.get("stock")), row.get("source") or "—", _trend_label(row),
            row.get("status") or "—", row.get("change") or "—",
            row.get("checked_at") or "—", _source_time(row) or "—",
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
        if self.tabs.select() == str(self.history_page):
            self.history_page.reload(reset=False)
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
            self._show_activity(f"读取本地记录失败 · {exc}", ERROR)

    def _reload_quotes(self):
        self.last_quote_poll = monotonic()
        state, quotes = self.api.latest_round()
        changed = quotes != self.quotes or state != self.quote_round
        self.quote_round = state
        if changed or not self.quote_count.get():
            self.quotes = quotes
            self._render_quotes()

    def _tab_changed(self, _):
        page = self.tabs.select()
        if page == str(self.quote_page):
            try:
                self._reload_quotes()
            except Exception as exc:
                self._show_activity(f"读取本地报价失败 · {exc}", ERROR)
        elif page == str(self.history_page):
            self.history_page.reload(reset=False)

    def _reload_alerts(self):
        def key(row):
            return (row.get("id"), row.get("checked_at"), row.get("url"),
                    row.get("title"), row.get("reason"))

        def values(row):
            return (row.get("checked_at") or "—", TIER_NAMES.get(str(row.get("tier")), "—"),
                    _price_label({"price": row.get("price"), "currency": row.get("currency") or "CNY"}),
                    row.get("delivery") or "—", row.get("title") or "—", row.get("shop") or "—",
                    row.get("reason") or "—", row.get("source") or "—")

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
            self.quote_selected_title.set("")
            self.quote_trend_detail.set("选中一条报价可查看详情")
            return
        title = " ".join(str(row.get("title") or "商品").split())
        if len(title) > 160:
            title = title[:159] + "…"
        self.quote_selected_title.set(title)
        total = _trend_detail(row, "总价", "trend_total", "trend_reason")
        hourly = _trend_detail(row, "小时价", "trend_hourly", "trend_hourly_reason")
        remaining = _price_number(row, "remaining_hours")
        if remaining is not None and remaining > 0:
            hours, minutes = divmod(round(remaining * 60), 60)
            total = f"剩余 {hours} 小时 {minutes:02d} 分 · {total}" if hours else f"剩余 {minutes} 分钟 · {total}"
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
            tags += ("available",) if sample.get("stock") is True else ("unconfirmed",)
            history.insert("", "end", tags=tags, values=(sample.get("checked_at") or "—",
                           _history_total(sample), _price_label(sample, "hourly_price"),
                           _stock_badge(sample.get("stock"))))
        dialog.bind("<Escape>", lambda _: dialog.destroy())

    def _show_activity(self, message, color=MUTED):
        self.progress.set(message)
        self.activity.itemconfigure(self.activity_dot, fill=color)

    def _start_refresh(self, queue_if_busy=False):
        if self.refreshing:
            self.refresh_requested = self.refresh_requested or queue_if_busy
            return
        self.refreshing = True
        self.refresh_requested = False
        self.last_started = monotonic()
        self.refresh_button.configure(state="disabled", text="采样中…")
        self._show_activity("正在采样…", ACCENT)
        Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        latest_report = ""

        def report(message):
            nonlocal latest_report
            latest_report = str(message)
            self.events.put(("report", latest_report))

        try:
            self.api.refresh(report)
        except Exception as exc:
            self.events.put(("refresh_error", f"采样遇到错误 · {exc}"))
        else:
            completed = datetime.now(BEIJING)
            elapsed = monotonic() - self.last_started
            result = latest_report if "本轮跳过" in latest_report else f"{completed:%H:%M:%S} 采样结束 · 用时 {elapsed:.1f} 秒"
            self.events.put(("done", result))

    def _tick(self):
        try:
            while True:
                kind, message = self.events.get_nowait()
                if kind in ("import_error", "imported"):
                    self._finish_import(kind, message)
                    continue
                if kind in ("alert_settings_error", "alert_settings_saved"):
                    self._finish_alert_preferences(kind, message)
                    continue
                self._show_activity(message, ERROR if kind == "refresh_error" else ACCENT)
                if kind in ("done", "refresh_error"):
                    self.refreshing = False
                    self.refresh_button.configure(state="normal", text="立即刷新")
                    self._reload_saved()
                    if self.refresh_requested:
                        self._start_refresh()
        except Empty:
            pass
        # Read the local table as a scan progresses. This never requests another shop page.
        if self.quote_table.winfo_ismapped() and self.last_quote_poll is not None:
            active = self.refreshing or (self.quote_round and self.quote_round["completed_at"] is None)
            interval = 0.5 if active else 3
            if monotonic() - self.last_quote_poll >= interval:
                try:
                    self._reload_quotes()
                except Exception as exc:
                    self._show_activity(f"读取本地报价失败 · {exc}", ERROR)
        if self.refreshing:
            self.next_refresh.set("正在采样")
        elif not self.automatic.get():
            self.next_refresh.set("自动刷新已暂停")
        elif self.last_started is not None:
            remaining = REFRESH_SECONDS - (monotonic() - self.last_started)
            if remaining <= 0:
                self._start_refresh()
            else:
                minutes, seconds = divmod(ceil(remaining), 60)
                self.next_refresh.set(f"距下次刷新 {minutes:02d}:{seconds:02d}")
        self.window.after(200, self._tick)


def run(api):
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    window = tk.Tk()
    DesktopMonitor(window, api)
    def close_window():
        api.close()
        window.destroy()

    window.protocol("WM_DELETE_WINDOW", close_window)
    window.mainloop()
