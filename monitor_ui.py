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

from email_settings_view import EmailSettingsPanel
from price_history_view import (ALL_TIERS, SOURCES, TIER_VALUES, PriceHistoryView,
                                beijing_time, product_update_label)
from trend_view import SERIES, TrendView


BEIJING = timezone(timedelta(hours=8))
BACKGROUND = "#F4F6FA"
SURFACE = "#FFFFFF"
TEXT = "#15253B"
MUTED = "#526279"
ACCENT = "#284F9B"
ACCENT_DARK = "#1D3E81"
BORDER = "#DDE4EE"
QUIET = "#EBF0F8"
ALTERNATE = "#F7F9FC"
ACTIVE = "#E5EDFA"
ERROR = "#A43437"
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
    "剩余 ≤ 2 天": 48,
    "剩余 ≤ 3 天": 72,
    "剩余 ≤ 4 天": 96,
    "剩余 ≤ 5 天": 120,
}

QUOTE_COLUMNS = (
    ("tier", "类别", 60, "center"),
    ("shop", "店铺", 116, "w"),
    ("title", "商品", 290, "w"),
    ("total_price", "总价", 86, "e"),
    ("hourly_price", "每小时估价", 100, "e"),
    ("stock", "库存", 84, "center"),
    ("source", "来源", 94, "center"),
    ("product_updated_at", "商品更新时间（北京）", 184, "center"),
    ("observed_change_at", "本机记录变动（北京）", 184, "center"),
    ("trend", "曲线比对", 98, "center"),
    ("status", "状态", 138, "w"),
    ("change", "变动", 82, "center"),
    ("checked_at", "采样时间（北京）", 157, "center"),
    ("source_time", "来源记录（北京）", 167, "center"),
)
COMPACT_QUOTE_FIRST = ("tier", "total_price", "hourly_price", "stock", "title", "shop")
COMPACT_QUOTE_COLUMNS = COMPACT_QUOTE_FIRST + tuple(
    key for key, _, _, _ in QUOTE_COLUMNS if key not in COMPACT_QUOTE_FIRST
)
SHOP_COLUMNS = (
    ("name", "店铺", 156, "w"),
    ("enabled", "监控", 104, "center"),
    ("url", "网址", 500, "w"),
    ("origin", "添加方式", 126, "w"),
)
STATUS_COLUMNS = (
    ("name", "来源", 186, "w"),
    ("checked_at", "检查时间（北京）", 158, "center"),
    ("message", "结果", 530, "w"),
)
HISTORY_COLUMNS = (
    ("checked_at", "本机采样（北京）", 150, "center"),
    ("product_updated_at", "商品更新时间（北京）", 174, "center"),
    ("observed_change_at", "本机记录变动（北京）", 174, "center"),
    ("total_price", "总价", 88, "e"),
    ("hourly_price", "每小时估价", 105, "e"),
    ("stock", "库存", 82, "center"),
)
ALERT_COLUMNS = (
    ("checked_at", "时间（北京）", 148, "center"),
    ("tier", "类别", 58, "center"),
    ("price", "总价", 76, "e"),
    ("delivery", "Windows 通知", 117, "w"),
    ("title", "商品", 252, "w"),
    ("shop", "店铺", 96, "w"),
    ("reason", "原因", 113, "w"),
    ("source", "来源", 94, "center"),
)
BLOCKLIST_COLUMNS = (
    ("title", "商品", 230, "w"),
    ("variant", "范围", 105, "w"),
    ("shop", "店铺", 100, "w"),
    ("blocked_at", "拉黑时间（北京）", 145, "center"),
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
    if row.get("source") not in ("PriceAI", "PriceMemo"):
        return ""
    moment = beijing_time(row.get("source_time"))
    return f"{moment:%Y-%m-%d %H:%M:%S}" if moment else ""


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
        self.platform_refresh_requested = False
        self.setting_quote_filters = False
        self.last_started = None
        self.last_quote_poll = None
        self.last_alert_poll = 0
        self.quote_token = None
        self.quote_round = None
        self.quotes = []
        self.quote_rows = {}
        self.quote_cells = {}
        self.shop_rows = {}
        self.status_rows = {}
        self.alert_rows = {}
        self.blocklist_rows = {}
        self.blocklist_dialog = None
        self.blocklist_busy = False
        self.sort_column = "total_price"
        self.sort_descending = False
        self.automatic = tk.BooleanVar(window, value=True)
        self.scan_interval_minutes = api.scan_interval_minutes()
        self.scan_interval_input = tk.StringVar(window, value=str(self.scan_interval_minutes))
        self.scan_interval_label = tk.StringVar(window, value=f"间隔 {self.scan_interval_minutes} 分钟")
        self.scan_interval_message = tk.StringVar(window)
        self.platform_16688 = tk.BooleanVar(window, value=True)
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
        self.next_refresh = tk.StringVar(window)
        self.progress = tk.StringVar(window, value="正在读取本地记录")
        self.status_detail = tk.StringVar(window)
        self.alert_detail = tk.StringVar(window)
        self.alert_summary = tk.StringVar(window)
        self.alert_rule_vars = {
            tier: dict(threshold=tk.StringVar(window), inclusive=tk.BooleanVar(window),
                       enabled=tk.BooleanVar(window))
            for tier in TIER_VALUES.values()
        }
        self.alert_saved_rules = {}
        self.alert_rule_entries = {}
        self.alert_rule_widgets = []
        self.alert_rule_text = tk.StringVar(window, value="提醒规则")
        self.alert_settings_status = tk.StringVar(window)
        self.alert_settings_busy = False
        self.setting_alert_rules = False
        self.navigation = {}
        self._style()
        self._build()
        self._load_alert_preferences()
        self._reload_saved()
        self._update_refresh_schedule()
        if self.progress.get() == "正在读取本地记录":
            self.progress.set("等待首次采样")
        self.window.after(150, self._start_refresh)
        self.window.after(200, self._tick)

    def _style(self):
        window = self.window
        window.title("头车 · 二车 · 三车 · Plus 价格监控")
        window.configure(background=BACKGROUND)
        self.dpi_scale = max(1, window.winfo_fpixels("1i") / 96)
        available_width = window.winfo_screenwidth()
        available_height = window.winfo_screenheight()
        window.minsize(min(self._px(650), int(available_width * .96)),
                       min(self._px(580), int(available_height * .87)))
        width = min(self._px(1312), int(available_width * .94))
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
        px = self._px
        style.configure("TFrame", background=BACKGROUND)
        style.configure("TLabel", background=BACKGROUND, foreground=TEXT)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("CardBorder.TFrame", background=BORDER)
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT)
        style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Title.TLabel", font=(family, 17, "bold"))
        style.configure("Brand.TLabel", background=SURFACE, font=(family, 15, "bold"), foreground=TEXT)
        style.configure("PageHeading.TLabel", font=(family, 13, "bold"), foreground=TEXT)
        style.configure("Section.TLabel", background=SURFACE, font=(family, 11, "bold"), foreground=TEXT)
        style.configure("CardError.TLabel", background=SURFACE, foreground=ERROR)
        style.configure("InlineError.TLabel", foreground=ERROR)
        style.configure("TCheckbutton", background=SURFACE, foreground=TEXT,
                        padding=(px(3), 0))
        style.map("TCheckbutton", background=[("active", SURFACE)], foreground=[("disabled", MUTED)])
        self._style_checkbox(style)
        style.configure("Header.TCheckbutton", background=SURFACE, foreground=MUTED, padding=0)
        style.map("Header.TCheckbutton", background=[("active", SURFACE)],
                  foreground=[("active", TEXT)])
        style.configure("TButton", background=SURFACE, foreground=TEXT,
                        padding=(px(12), px(6)), bordercolor=BORDER, borderwidth=1, relief="flat",
                        lightcolor=SURFACE, darkcolor=SURFACE, focusthickness=1, focuscolor=ACCENT)
        style.map("TButton", background=[("disabled", QUIET), ("active", ACTIVE)],
                  foreground=[("disabled", MUTED)], bordercolor=[("focus", ACCENT)])
        style.configure("Accent.TButton", background=ACCENT, foreground=SURFACE,
                        bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)
        style.map("Accent.TButton", background=[("disabled", QUIET), ("active", ACCENT_DARK)],
                  foreground=[("disabled", MUTED), ("active", SURFACE)],
                  bordercolor=[("disabled", BORDER), ("focus", ACCENT_DARK)])
        style.configure("Quiet.TButton", background=QUIET, foreground=ACCENT_DARK,
                        borderwidth=0, lightcolor=QUIET, darkcolor=QUIET, bordercolor=QUIET)
        style.configure("Nav.TButton", background=SURFACE, foreground=MUTED, borderwidth=0,
                        lightcolor=SURFACE, darkcolor=SURFACE, bordercolor=SURFACE,
                        font=(family, 10, "bold"), padding=(px(10), px(7)))
        style.map("Nav.TButton", background=[("selected", ACTIVE), ("active", QUIET)],
                  foreground=[("selected", ACCENT_DARK), ("active", TEXT)],
                  lightcolor=[("selected", ACTIVE), ("active", QUIET)],
                  darkcolor=[("selected", ACTIVE), ("active", QUIET)])
        style.configure("Rule.TCheckbutton", padding=(0, 0))
        for tier, series in SERIES.items():
            style.configure(f"Rule{tier}.TLabel", background=SURFACE, foreground=series["ink"],
                            font=(family, 11, "bold"))
        style.configure("TCombobox", fieldbackground=SURFACE, foreground=TEXT,
                        background=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE, arrowsize=px(12),
                        bordercolor=BORDER, arrowcolor=MUTED, padding=(px(7), px(5)))
        style.map("TCombobox", fieldbackground=[("readonly", SURFACE)],
                  foreground=[("readonly", TEXT)], selectbackground=[("readonly", SURFACE)],
                  selectforeground=[("readonly", TEXT)], background=[("active", QUIET)],
                  bordercolor=[("focus", ACCENT)])
        window.option_add("*TCombobox*Listbox.background", SURFACE)
        window.option_add("*TCombobox*Listbox.foreground", TEXT)
        window.option_add("*TCombobox*Listbox.selectBackground", ACTIVE)
        window.option_add("*TCombobox*Listbox.selectForeground", ACCENT_DARK)
        style.configure("TEntry", fieldbackground=SURFACE, foreground=TEXT, bordercolor=BORDER,
                        lightcolor=SURFACE, darkcolor=SURFACE, padding=(px(7), px(5)))
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        style.configure("Rule.TEntry", padding=(px(7), px(3)))
        style.layout("Pages.TNotebook", [])
        style.layout("Pages.TNotebook.Tab", [])
        style.configure("Pages.TNotebook", background=BACKGROUND, borderwidth=0, padding=0,
                        bordercolor=BACKGROUND, lightcolor=BACKGROUND, darkcolor=BACKGROUND)
        style.configure("Treeview", rowheight=px(34), foreground=TEXT, relief="flat",
                        fieldbackground=SURFACE, background=SURFACE, bordercolor=BORDER, borderwidth=0)
        style.configure("Treeview.Heading", background=QUIET, foreground=MUTED, relief="flat", borderwidth=0,
                        font=(family, 9, "bold"), padding=(px(7), px(8)),
                        bordercolor=QUIET, lightcolor=QUIET, darkcolor=QUIET)
        style.configure("Compact.Treeview", rowheight=px(28))
        style.configure("Compact.Treeview.Heading", padding=(px(7), px(5)))
        style.map("Treeview.Heading", background=[("active", ACTIVE)], foreground=[("active", TEXT)])
        style.map("Treeview", background=[("selected", ACTIVE)], foreground=[("selected", ACCENT_DARK)])
        for scrollbar in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(scrollbar, background=BORDER, troughcolor=SURFACE, bordercolor=SURFACE,
                            arrowcolor=MUTED, arrowsize=px(10), relief="flat")
            style.map(scrollbar, background=[("active", "#AFBDD3")])

    def _style_checkbox(self, style):
        px = self._px
        end = px(13)
        images = []
        check = ((3, 6), (4, 7), (5, 8), (6, 7), (7, 6), (8, 5), (9, 4))
        for border, fill, mark in (("#9AAAC1", SURFACE, ""), (ACCENT, ACCENT, SURFACE),
                                   (BORDER, QUIET, ""), (BORDER, ACTIVE, MUTED)):
            icon = tk.PhotoImage(master=self.window, width=px(19), height=px(15))
            icon.put(border, to=(1, 1, end, end))
            icon.put(fill, to=(2, 2, end - 1, end - 1))
            if mark:
                for x, y in check:
                    icon.put(mark, to=(px(x), px(y), px(x + 1), px(y + 2)))
            images.append(icon)
        off, on, disabled_off, disabled_on = images
        self.checkbox_images = images
        style.element_create("AppCheckbox.indicator", "image", off,
                             ("disabled", "selected", disabled_on), ("disabled", disabled_off), ("selected", on))
        layout = style.layout("TCheckbutton")
        children = layout[0][1]["children"]
        children[0] = ("AppCheckbox.indicator", children[0][1])
        style.layout("TCheckbutton", layout)

    def _px(self, value):
        return round(value * self.dpi_scale)

    def _build(self):
        px = self._px
        outer = ttk.Frame(self.window, padding=(px(16), px(12), px(16), px(8)))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        header_border = ttk.Frame(outer, style="CardBorder.TFrame", padding=1)
        header_border.grid(row=0, column=0, sticky="ew")
        header = ttk.Frame(header_border, style="Card.TFrame", padding=(px(13), px(7)))
        header.pack(fill="x")
        header.columnconfigure(1, weight=1)
        brand = ttk.Frame(header, style="Card.TFrame")
        brand.grid(row=0, column=0, sticky="w")
        mark = tk.Canvas(brand, width=px(31), height=px(31), background=SURFACE,
                         highlightthickness=0, borderwidth=0, takefocus=False)
        mark.pack(side="left", padx=(0, px(9)))
        corners = (2, 7, 7, 2, 24, 2, 29, 7, 29, 24, 24, 29, 7, 29, 2, 24)
        mark.create_polygon(*(px(value) for value in corners), fill=ACCENT)
        mark.create_line(px(8), px(21), px(13), px(15), px(17), px(18), px(23), px(10),
                         fill=SURFACE, width=max(2, px(2)), capstyle="round", joinstyle="round")
        ttk.Label(brand, text="价格监控", style="Brand.TLabel").pack(side="left")
        actions = ttk.Frame(header, style="Card.TFrame")
        actions.grid(row=0, column=2, sticky="e")
        self.auto_refresh_check = ttk.Checkbutton(
            actions, text="自动刷新", variable=self.automatic, command=self._update_refresh_schedule,
            style="Header.TCheckbutton")
        self.auto_refresh_check.pack(side="left", padx=(0, px(9)))
        self.scan_interval_button = ttk.Button(actions, textvariable=self.scan_interval_label,
                                               command=self._focus_scan_interval, style="Quiet.TButton", width=12)
        self.scan_interval_button.pack(side="left", padx=(0, px(8)))
        self.alert_rule_button = ttk.Button(actions, textvariable=self.alert_rule_text,
                                            command=self._focus_alert_settings, style="Quiet.TButton", width=13)
        self.alert_rule_button.pack(side="left", padx=(0, px(8)))
        self.refresh_button = ttk.Button(actions, text="立即刷新", command=self._start_refresh,
                                         style="Accent.TButton", width=9)
        self.refresh_button.pack(side="left")

        body = ttk.Frame(outer)
        body.grid(row=1, column=0, sticky="nsew", pady=(px(9), 0))
        tabs = ttk.Notebook(body, style="Pages.TNotebook", takefocus=False)
        self.tabs = tabs
        tabs.pack(fill="both", expand=True)
        self.trend = TrendView(tabs, lambda tier, metric: self.api.trend(tier, metric),
                               self._px, self._open_url, self._show_trend_quotes,
                               block_offer=self._confirm_block_offer)
        tabs.add(self.trend, text="趋势概览")
        self._build_quotes(tabs)
        self.history_page = PriceHistoryView(tabs, self.api, self._px, self._open_url)
        tabs.add(self.history_page, text="本地历史")
        self._build_alerts(tabs)
        self._build_shops(tabs)
        self._build_status(tabs)
        nav = self._build_navigation(header)
        tabs.bind("<<NotebookTabChanged>>", self._tab_changed)

        def arrange_header(event):
            # Compact windows keep all navigation visible beneath the refresh controls.
            fitted = event.width - px(26)
            actions_width = actions.winfo_reqwidth()
            sides = brand.winfo_reqwidth() + actions_width
            inline = fitted >= sides + nav.winfo_reqwidth() + px(50)
            arrangement = (0, 1, 1) if inline else (1, 0, 3)
            row, column, span = arrangement
            nav.grid(row=row, column=column, columnspan=span, sticky="ew",
                     padx=px(22) if inline else 0, pady=0 if inline else (px(6), 0))

        header.bind("<Configure>", arrange_header)
        footer_line = ttk.Frame(outer, padding=(px(5), px(6), px(5), 0))
        footer_line.grid(row=2, column=0, sticky="ew", pady=(px(5), 0))
        dot_size = px(7)
        self.activity = tk.Canvas(footer_line, width=dot_size, height=dot_size, background=BACKGROUND,
                                  highlightthickness=0, borderwidth=0, takefocus=False)
        self.activity.pack(side="left", padx=(0, px(8)))
        self.activity_dot = self.activity.create_oval(0, 0, dot_size - 1, dot_size - 1, fill=MUTED, width=0)
        schedule = ttk.Label(footer_line, textvariable=self.next_refresh, style="Muted.TLabel")
        schedule.pack(side="right", padx=(px(11), 0))
        progress = ttk.Label(footer_line, textvariable=self.progress, style="Muted.TLabel")
        progress.pack(side="left", fill="x", expand=True)
        footer_line.bind("<Configure>", lambda event: progress.configure(
            wraplength=max(px(160), event.width - schedule.winfo_reqwidth() - px(40))))

    def _build_navigation(self, header):
        px = self._px
        nav = ttk.Frame(header, style="Card.TFrame")
        for index, page in enumerate(self.tabs.tabs()):
            item = ttk.Frame(nav, style="Card.TFrame")
            item.grid(row=0, column=index, sticky="ew", padx=px(1))
            nav.columnconfigure(index, weight=1, uniform="section")
            indicator = tk.Frame(item, background=SURFACE, height=px(2))
            button = ttk.Button(item, text=self.tabs.tab(page, "text"), style="Nav.TButton",
                                command=lambda target=page: self.tabs.select(target))
            button.pack(fill="x")
            indicator.pack(fill="x", padx=px(12))
            self.navigation[page] = (item, button, indicator)
        nav.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(px(6), 0))
        self._select_navigation(self.tabs.select())
        return nav

    def _select_navigation(self, page):
        for target, (_, button, indicator) in self.navigation.items():
            button.state(["selected" if target == page else "!selected"])
            indicator.configure(background=ACCENT if target == page else SURFACE)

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
        view.tag_configure("alternate", background=ALTERNATE)
        view.tag_configure("available", foreground=TEXT)
        view.tag_configure("unconfirmed", foreground=MUTED)
        return view

    def _filter(self, toolbar, variable, choices, width, column):
        select = ttk.Combobox(toolbar, textvariable=variable, values=choices,
                              width=width, state="readonly")
        select.grid(row=0, column=column, sticky="ew", padx=(0, self._px(7)))
        variable.trace_add("write", self._render_quotes)

    def _build_quotes(self, tabs):
        px = self._px
        page = ttk.Frame(tabs, padding=(px(2), px(2), px(2), 0))
        self.quote_page = page
        tabs.add(page, text="本轮报价")
        filter_border = ttk.Frame(page, style="CardBorder.TFrame", padding=1)
        filter_border.pack(fill="x", pady=(0, px(9)))
        filters = ttk.Frame(filter_border, style="Card.TFrame", padding=(px(9), px(8)))
        filters.pack(fill="x")
        filters.columnconfigure(2, weight=1)
        basic = ttk.Frame(filters, style="Card.TFrame")
        basic.grid(row=0, column=0, sticky="w")
        self._filter(basic, self.tier, (ALL_TIERS, *TIER_VALUES), 8, 0)
        self._filter(basic, self.source, tuple(SOURCES), 10, 1)
        self._filter(basic, self.stock, ("全部库存", "有货", "缺货", "库存未知"), 8, 2)
        advanced = ttk.Frame(filters, style="Card.TFrame")
        advanced.grid(row=0, column=1, sticky="w")
        self._filter(advanced, self.remaining, (REMAINING_ALL, *REMAINING_FILTERS), 12, 0)
        self._filter(advanced, self.trend_filter, (TREND_ALL, *TREND_FILTERS), 12, 1)
        search_group = ttk.Frame(filters, style="Card.TFrame")
        search_group.grid(row=0, column=2, sticky="ew")
        ttk.Label(search_group, text="搜索", style="CardMuted.TLabel").pack(side="left", padx=(0, px(7)))
        ttk.Entry(search_group, textvariable=self.search, width=10).pack(side="left", fill="x", expand=True)
        layout = "single"

        def arrange_filters(event):
            nonlocal layout
            filters_width = basic.winfo_reqwidth() + advanced.winfo_reqwidth()
            if event.width >= filters_width + search_group.winfo_reqwidth():
                chosen = "single"
            elif event.width >= filters_width:
                chosen = "search_below"
            else:
                chosen = "split_filters"
            if chosen == layout:
                return

            layout = chosen
            if chosen == "split_filters":
                advanced.grid_configure(row=1, column=0, pady=(px(7), 0))
                search_group.grid_configure(row=1, column=1, columnspan=2, pady=(px(7), 0))
            else:
                advanced.grid_configure(row=0, column=1, pady=0)
                if chosen == "single":
                    search_group.grid_configure(row=0, column=2, columnspan=1, pady=0)
                else:
                    search_group.grid_configure(row=1, column=0, columnspan=3, pady=(px(7), 0))

        filters.bind("<Configure>", arrange_filters)
        self.search.trace_add("write", self._render_quotes)
        detail_border = ttk.Frame(page, style="CardBorder.TFrame", padding=1)
        detail_border.pack(side="bottom", fill="x", pady=(px(9), 0))
        detail_card = ttk.Frame(detail_border, style="Card.TFrame", padding=(px(12), px(8)))
        detail_card.pack(fill="x")
        detail_card.columnconfigure(0, weight=1)
        tools = ttk.Frame(detail_card, style="Card.TFrame")
        tools.grid(row=0, column=1, sticky="e", padx=(px(10), 0))
        self.open_quote = ttk.Button(tools, text="打开商品 ↗", command=lambda: self._open_row(
            None, self.quote_table, self.quote_rows), style="Accent.TButton")
        self.open_quote.pack(side="right")
        self.open_history = ttk.Button(tools, text="价格历史", command=self._show_history)
        self.open_history.pack(side="right", padx=(0, px(6)))
        self.block_quote = ttk.Button(tools, text="拉黑商品", command=lambda: self._confirm_block_offer(
            self._selected(self.quote_table, self.quote_rows)))
        self.block_quote.pack(side="right", padx=(0, px(6)))
        title = ttk.Label(detail_card, textvariable=self.quote_selected_title, justify="left",
                          style="Section.TLabel", width=1)
        title.grid(row=0, column=0, sticky="ew")
        details = ttk.Label(detail_card, textvariable=self.quote_trend_detail, justify="left", anchor="nw",
                            style="CardMuted.TLabel")
        details.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(3), 0))

        def fit_details(event):
            details.configure(wraplength=max(px(155), event.width - px(26)))

        detail_card.bind("<Configure>", fit_details)
        quote_footer = ttk.Frame(page)
        quote_footer.pack(side="bottom", fill="x", pady=(px(7), 0))
        self.blocklist_button = ttk.Button(quote_footer, text="商品黑名单", style="Quiet.TButton",
                                          command=self._show_blocklist)
        self.blocklist_button.pack(side="left")
        ttk.Label(quote_footer, textvariable=self.quote_count, style="Muted.TLabel").pack(side="right")
        self.quote_table = self._table(page, QUOTE_COLUMNS)
        self.quote_table.column("title", stretch=False)
        self.quote_table.bind("<Configure>", self._fit_quote_columns)
        self.quote_table.bind("<<TreeviewSelect>>", self._quote_selection)
        self.quote_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self.quote_table.bind("<Return>", lambda event: self._open_row(event, self.quote_table, self.quote_rows))
        self.quote_menu = tk.Menu(self.quote_table, tearoff=False)
        self.quote_table.bind("<Button-3>", self._quote_context_menu)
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
        self.tabs.select(self.quote_page)
        try:
            if not self._reload_quotes():
                self._render_quotes()
        except Exception as exc:
            self._show_activity(f"读取本地报价失败 · {exc}", ERROR)
        self.quote_table.yview_moveto(0)
        self.quote_table.xview_moveto(0)
        top_rows = self.quote_table.get_children()
        if top_rows:
            self.quote_table.selection_set(top_rows[0])
            self.quote_table.focus(top_rows[0])
        self._quote_selection()

    def _build_shops(self, tabs):
        page = ttk.Frame(tabs, padding=(self._px(2), self._px(2), self._px(2), 0))
        self.shop_page = page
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
        self.platform_16688_check = ttk.Checkbutton(
            form, text="启用 16688", variable=self.platform_16688, command=self._toggle_platform_16688)
        self.platform_16688_check.grid(row=1, column=0, columnspan=5, sticky="w", pady=(self._px(9), 0))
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
        px = self._px
        page = ttk.Frame(tabs, padding=(px(2), px(2), px(2), 0))
        self.status_page = page
        tabs.add(page, text="采样状态")
        schedule = ttk.Frame(page)
        schedule.pack(fill="x", pady=(0, px(8)))
        ttk.Label(schedule, text="扫描间隔").pack(side="left", padx=(0, px(8)))
        self.scan_interval_entry = ttk.Entry(schedule, textvariable=self.scan_interval_input, width=6)
        self.scan_interval_entry.pack(side="left")
        self.scan_interval_entry.bind("<Return>", self._save_scan_interval)
        ttk.Label(schedule, text="分钟").pack(side="left", padx=(px(6), px(9)))
        self.save_scan_interval = ttk.Button(schedule, text="保存间隔", command=self._save_scan_interval,
                                             style="Quiet.TButton", state="disabled")
        self.save_scan_interval.pack(side="left", padx=(0, px(10)))
        self.scan_interval_note = ttk.Label(schedule, textvariable=self.scan_interval_message, style="Muted.TLabel")
        self.scan_interval_note.pack(side="left")
        self.scan_interval_input.trace_add("write", self._scan_interval_edited)

        detail = ttk.Label(page, textvariable=self.status_detail, style="Muted.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(px(8), 0))
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(200, event.width - px(24))))
        self.status_table = self._table(page, STATUS_COLUMNS)
        self.status_table.bind("<<TreeviewSelect>>", self._status_selection)

    def _focus_scan_interval(self):
        self.tabs.select(self.status_page)
        self.scan_interval_entry.focus_set()
        self.scan_interval_entry.selection_range(0, tk.END)

    def _scan_interval_edited(self, *_):
        dirty = self.scan_interval_input.get().strip() != str(self.scan_interval_minutes)
        self.save_scan_interval.configure(state="normal" if dirty else "disabled")
        self.scan_interval_message.set("")

    def _save_scan_interval(self, _=None):
        try:
            minutes = self.api.set_scan_interval_minutes(self.scan_interval_input.get())
        except ValueError as exc:
            self.scan_interval_note.configure(style="InlineError.TLabel")
            self.scan_interval_message.set(str(exc))
        except Exception as exc:
            self.scan_interval_note.configure(style="InlineError.TLabel")
            self.scan_interval_message.set(f"保存失败 · {exc}")
        else:
            self.scan_interval_minutes = minutes
            self.scan_interval_input.set(str(minutes))
            self.scan_interval_label.set(f"间隔 {minutes} 分钟")
            self.scan_interval_note.configure(style="Muted.TLabel")
            self.scan_interval_message.set("已保存")
            self._update_refresh_schedule()
        return "break"

    def _build_alerts(self, tabs):
        px = self._px
        page = ttk.Frame(tabs, padding=(px(2), px(2), px(2), 0))
        self.alert_page = page
        tabs.add(page, text="到价提醒")
        actions = ttk.Frame(page)
        actions.pack(fill="x", pady=(0, px(8)))
        actions.columnconfigure(1, weight=1)
        ttk.Label(actions, text="到价规则", style="PageHeading.TLabel").grid(row=0, column=0, sticky="w")
        self.alert_settings_note = ttk.Label(actions, textvariable=self.alert_settings_status,
                                             style="Muted.TLabel", width=1)
        self.alert_settings_note.grid(row=0, column=1, sticky="ew", padx=px(11))
        self.alert_settings_note.bind("<Configure>", lambda event: self.alert_settings_note.configure(
            wraplength=event.width))
        self.save_alert_preferences = ttk.Button(actions, text="保存规则", command=self._save_alert_preferences,
                                                 style="Accent.TButton", state="disabled")
        self.save_alert_preferences.grid(row=0, column=2, sticky="e")
        cards = ttk.Frame(page)
        cards.pack(fill="x", pady=(0, px(7)))
        rules = [self._build_alert_rule(cards, name, tier) for name, tier in TIER_VALUES.items()]
        columns = 0

        def arrange_rules(event=None):
            nonlocal columns
            width = event.width if event else 0
            minimum = max(card.winfo_reqwidth() for card in rules)
            target = 4 if width >= 4 * minimum + px(24) else 2
            if columns == target:
                return
            columns = target
            for index in range(4):
                cards.columnconfigure(index, weight=int(index < columns),
                                      uniform="rule" if index < columns else "")
            for index, card in enumerate(rules):
                row, column = divmod(index, columns)
                card.grid(row=row, column=column, sticky="nsew",
                          padx=(0, px(8)) if column < columns - 1 else 0,
                          pady=(px(7), 0) if row else 0)

        arrange_rules()
        cards.bind("<Configure>", arrange_rules)
        toolbar = ttk.Frame(page)
        toolbar.pack(fill="x", pady=(0, px(7)))
        ttk.Label(toolbar, text="提醒记录", style="PageHeading.TLabel").pack(
            side="left", padx=(0, px(10)))
        select = ttk.Combobox(toolbar, textvariable=self.alert_tier,
                              values=(ALL_TIERS, *TIER_VALUES), width=8, state="readonly")
        select.pack(side="left", padx=(0, self._px(8)))
        select.bind("<<ComboboxSelected>>", lambda _: self._reload_alerts())
        ttk.Label(toolbar, textvariable=self.alert_summary, style="Muted.TLabel").pack(side="left")
        self.email_settings = EmailSettingsPanel(toolbar, self.api, px, dialog_parent=self.window)
        self.email_settings.pack(side="right", padx=(px(8), 0))
        toolbar.bind("<Configure>", lambda event: self.email_settings.set_compact(event.width < px(850)))
        footer = ttk.Frame(page)
        footer.pack(side="bottom", fill="x", pady=(self._px(8), 0))
        self.open_alert = ttk.Button(footer, text="打开商品", command=lambda: self._open_row(
            None, self.alert_table, self.alert_rows))
        self.open_alert.pack(side="left", padx=(0, self._px(9)))
        detail = ttk.Label(footer, textvariable=self.alert_detail, style="Muted.TLabel", justify="left")
        detail.pack(side="left", fill="x", expand=True)
        page.bind("<Configure>", lambda event: detail.configure(wraplength=max(180, event.width - self._px(135))))
        self.alert_table = self._table(page, ALERT_COLUMNS)
        self.alert_table.configure(style="Compact.Treeview")
        self.alert_table.bind("<<TreeviewSelect>>", self._alert_selection)
        self.alert_table.bind("<Double-Button-1>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        self.alert_table.bind("<Return>", lambda event: self._open_row(event, self.alert_table, self.alert_rows))
        self._alert_selection()

    def _build_alert_rule(self, parent, name, tier):
        px = self._px
        values = self.alert_rule_vars[tier]
        border = ttk.Frame(parent, style="CardBorder.TFrame", padding=1)
        card = ttk.Frame(border, style="Card.TFrame", padding=(px(11), px(5)))
        card.pack(fill="both", expand=True)
        card.columnconfigure(1, weight=1)
        glyph = SERIES[tier]["glyph"]
        ttk.Label(card, text=f"{glyph}  {name}", style=f"Rule{tier}.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, px(4)))
        enable = ttk.Checkbutton(card, text="启用", variable=values["enabled"], style="Rule.TCheckbutton")
        enable.grid(row=0, column=2, sticky="e", pady=(0, px(4)))
        ttk.Label(card, text="总价 ¥", style="CardMuted.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, px(6)))
        entry = ttk.Entry(card, textvariable=values["threshold"], width=8, justify="right", style="Rule.TEntry")
        entry.grid(row=1, column=1, sticky="ew")
        entry.bind("<Return>", self._save_alert_preferences)
        inclusive = ttk.Checkbutton(card, text="含等于", variable=values["inclusive"], style="Rule.TCheckbutton")
        inclusive.grid(row=1, column=2, sticky="e", padx=(px(8), 0))
        self.alert_rule_entries[tier] = entry
        self.alert_rule_widgets.extend((enable, entry, inclusive))
        for value in values.values():
            value.trace_add("write", self._alert_rule_edited)
        return border

    def _focus_alert_settings(self):
        self.tabs.select(self.alert_page)
        entry = self.alert_rule_entries[TIER_VALUES.get(self.alert_tier.get(), 1)]
        entry.focus_set()
        entry.selection_range(0, tk.END)

    def _load_alert_preferences(self):
        try:
            preferences = self.api.alert_preferences_by_tier()
        except Exception as exc:
            self._alert_settings_message(f"读取提醒设置失败 · {exc}", error=True)
        else:
            self._display_alert_preferences(preferences)
            self._alert_settings_message("确认有货且达到目标总价时提醒")

    def _display_alert_preferences(self, preferences):
        self.setting_alert_rules = True
        try:
            for tier, values in preferences.items():
                for field, value in values.items():
                    self.alert_rule_vars[tier][field].set(value)
        finally:
            self.setting_alert_rules = False
        self.alert_saved_rules = preferences
        enabled = {tier: rule["threshold"] for tier, rule in preferences.items() if rule["enabled"]}
        self.alert_rule_text.set(f"{len(enabled)} 类提醒开启" if enabled else "提醒已暂停")
        self.trend.set_alert_targets(enabled)
        self.save_alert_preferences.configure(state="disabled")

    def _alert_settings_message(self, text, *, error=False):
        self.alert_settings_status.set(text)
        self.alert_settings_note.configure(style="InlineError.TLabel" if error else "Muted.TLabel")

    def _draft_alert_rules(self):
        return {
            tier: {field: value.get() for field, value in values.items()}
            for tier, values in self.alert_rule_vars.items()
        }

    def _alert_rule_edited(self, *_):
        if self.setting_alert_rules or self.alert_settings_busy:
            return
        modified = self._draft_alert_rules() != self.alert_saved_rules
        self.save_alert_preferences.configure(state="normal" if modified else "disabled")
        self._alert_settings_message("修改未保存" if modified else "确认有货且达到目标总价时提醒")

    def _save_alert_preferences(self, _=None):
        if self.alert_settings_busy:
            return
        changes = {tier: values for tier, values in self._draft_alert_rules().items()
                   if values != self.alert_saved_rules.get(tier)}
        if not changes:
            return
        self.alert_settings_busy = True
        self._set_alert_input_state("disabled")
        self._alert_settings_message("正在保存规则…")
        Thread(target=self._save_alert_preferences_worker, args=(changes,), daemon=True).start()

    def _save_alert_preferences_worker(self, rules):
        try:
            preferences = self.api.set_alert_preferences_by_tier(rules)
        except Exception as exc:
            self.events.put(("alert_settings_error", str(exc)))
        else:
            self.events.put(("alert_settings_saved", preferences))

    def _set_alert_input_state(self, state):
        for widget in (*self.alert_rule_widgets, self.save_alert_preferences):
            widget.configure(state=state)

    def _finish_alert_preferences(self, kind, result):
        self.alert_settings_busy = False
        self._set_alert_input_state("normal")
        if kind == "alert_settings_error":
            self._alert_settings_message(f"保存失败 · {result}", error=True)
            return
        self._display_alert_preferences(result)
        self._alert_settings_message("已保存 · 下一轮采样生效")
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
        if self.sort_column in ("total_price", "hourly_price", "product_updated_at", "observed_change_at"):
            present = []
            missing = []
            for row in rows:
                if self.sort_column == "product_updated_at":
                    key = beijing_time(row.get("product_updated_at"))
                elif self.sort_column == "observed_change_at":
                    key = row.get("observed_change_at") or None
                else:
                    key = _price_key(row, self.sort_column)
                if key is None:
                    missing.append(row)
                else:
                    present.append((key, row))
            present.sort(key=lambda entry: entry[0], reverse=self.sort_descending)
            rows = [row for _, row in present] + missing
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
        self._update_quote_table(rows)
        stamp = self.quote_round and self.quote_round.get("started_at")
        batch_time = datetime.fromtimestamp(stamp, BEIJING).strftime("%m-%d %H:%M:%S") if stamp else ""
        count_text = f"本轮 {batch_time}  ·  显示 {len(rows)} / {len(self.quotes)} 条" if stamp else "等待本轮报价"
        if self.quote_count.get() != count_text:
            self.quote_count.set(count_text)

    def _update_quote_table(self, rows):
        table = self.quote_table
        old_rows = self.quote_rows
        previous = {_quote_key(row): (item, offset) for offset, (item, row) in enumerate(old_rows.items())}
        selected = self._selected(table, old_rows)
        top, _ = table.yview()
        left, _ = table.xview()
        index, cells = {}, {}

        for offset, row in enumerate(rows):
            stock_tag = "available" if row.get("stock") is True else "unconfirmed"
            match = previous.pop(_quote_key(row), None)
            tags = ("alternate", stock_tag) if offset % 2 else (stock_tag,)
            if match is None:
                values = self._quote_values(row)
                item = table.insert("", "end", values=values, tags=tags)
            else:
                item, old_offset = match
                old = old_rows[item]
                old_values = self.quote_cells[item]
                values = old_values if old == row else self._quote_values(row)
                changes = {}
                if old_values != values:
                    changes["values"] = values
                if old_offset % 2 != offset % 2 or (old.get("stock") is True) != (row.get("stock") is True):
                    changes["tags"] = tags
                if changes:
                    table.item(item, **changes)
            index[item] = row
            cells[item] = values

        removed = old_rows.keys() - index.keys()
        if removed:
            table.delete(*removed)
        order = tuple(index)
        if old_rows and order != tuple(old_rows):
            table.set_children("", *order)
            table.yview_moveto(top)
            table.xview_moveto(left)
        self.quote_rows, self.quote_cells = index, cells
        if selected != self._selected(table, index):
            self._quote_selection()

    @staticmethod
    def _quote_values(row):
        return (
            TIER_NAMES.get(str(row.get("tier")), "—"),
            row.get("shop") or "—", row.get("title") or "—",
            _price_label(row, "total_price"), _price_label(row, "hourly_price"),
            _stock_badge(row.get("stock")), row.get("source") or "—", product_update_label(row),
            row.get("observed_change_at") or "—", _trend_label(row),
            row.get("status") or "—", row.get("change") or "—",
            row.get("checked_at") or "—", _source_time(row) or "—",
        )

    def _sort(self, column):
        self.sort_descending = (not self.sort_descending if column == self.sort_column
                                else column in ("product_updated_at", "observed_change_at"))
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
            if self.tabs.select() == str(self.quote_page):
                self._reload_quotes()
            self._reload_shops()
            self._reload_statuses()
        except Exception as exc:
            self._show_activity(f"读取本地记录失败 · {exc}", ERROR)

    def _reload_quotes(self):
        self.last_quote_poll = monotonic()
        if read_changed := getattr(self.api, "latest_round_if_changed", None):
            self.quote_token, result = read_changed(self.quote_token)
            if result is None:
                return False
            state, quotes = result
        else:
            state, quotes = self.api.latest_round()
        changed = quotes != self.quotes or state != self.quote_round
        self.quote_round = state
        if changed or not self.quote_count.get():
            self.quotes = quotes
            self._render_quotes()
            return True
        return False

    def _tab_changed(self, _):
        page = self.tabs.select()
        self._select_navigation(page)
        if page == str(self.quote_page):
            try:
                self._reload_quotes()
            except Exception as exc:
                self._show_activity(f"读取本地报价失败 · {exc}", ERROR)
        elif page == str(self.history_page):
            self.history_page.reload(reset=False)
        elif page == str(self.alert_page):
            self._reload_alerts()
        elif page == str(self.shop_page):
            try:
                self._reload_shops()
            except Exception as exc:
                self._show_activity(f"读取店铺失败 · {exc}", ERROR)

    def _reload_alerts(self, *, reload_settings=True):
        self.last_alert_poll = monotonic()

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
        if rows != list(self.alert_rows.values()):
            selected = self._selected(self.alert_table, self.alert_rows)
            self.alert_rows = self._update_table(self.alert_table, rows, key(selected) if selected else None,
                                                key, values)
            self._alert_selection()
        if reload_settings:
            self.email_settings.reload()

    def _reload_shops(self):
        self.platform_16688.set(self.api.platform_16688_enabled())
        selected = self._selected(self.shop_table, self.shop_rows)

        def values(row):
            state = "监控中" if row.get("enabled") else "已暂停"
            if row.get("platform_paused"):
                state = "平台已暂停"
            return row.get("name") or "—", state, row.get("url") or "—", row.get("origin") or "—"

        self.shop_rows = self._update_table(
            self.shop_table, self.api.shops(), selected.get("url") if selected else None,
            lambda row: row.get("url"), values)
        self._shop_selection()

    def _reload_statuses(self):
        selected = self._selected(self.status_table, self.status_rows)
        self.status_rows = self._update_table(
            self.status_table, self.api.statuses(), selected.get("name") if selected else None,
            lambda row: row.get("name"),
            lambda row: (row.get("name") or "—", row.get("checked_at") or "—", row.get("message") or "—"))
        self._status_selection()

    def _toggle_platform_16688(self):
        enabled = self.platform_16688.get()
        try:
            self.api.set_platform_16688_enabled(enabled)
        except Exception as exc:
            self.platform_16688.set(not enabled)
            messagebox.showerror("保存 16688 设置失败", str(exc), parent=self.window)
            return

        # Cancel an earlier enable request without cancelling a refresh caused
        # by adding or enabling an individual shop.
        self.platform_refresh_requested = enabled and self.refreshing
        self.quote_token = None
        try:
            self._reload_shops()
            self._reload_quotes()
            self._reload_statuses()
        except Exception as exc:
            self._show_activity(f"16688 设置已保存 · 读取本地记录失败 · {exc}", ERROR)
        else:
            self._show_activity("16688 已启用" if enabled else "16688 已暂停")
        if enabled and not self.refreshing:
            self._start_refresh()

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
        if enable and not row.get("platform_paused"):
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
        self.block_quote.configure(state="normal" if row and row.get("url") and not self.blocklist_busy
                                   else "disabled")
        if not row:
            self.quote_selected_title.set("选择一条报价")
            self.quote_trend_detail.set("")
            return
        title = " ".join(str(row.get("title") or "商品").split())
        if len(title) > 160:
            title = title[:159] + "…"
        self.quote_selected_title.set(title)
        updated = [f"商品更新时间（北京） {product_update_label(row)}",
                   f"本机记录变动 {row.get('observed_change_at') or '未记录'}"]
        if listed := beijing_time(row.get("listed_at")):
            updated.append(f"上架 {listed:%Y-%m-%d %H:%M:%S}")
        total = _trend_detail(row, "总价", "trend_total", "trend_reason")
        hourly = _trend_detail(row, "小时价", "trend_hourly", "trend_hourly_reason")
        remaining = _price_number(row, "remaining_hours")
        if remaining is not None and remaining > 0:
            hours, minutes = divmod(round(remaining * 60), 60)
            days, hours = divmod(hours, 24)
            if days:
                duration = f"{days} 天 {hours} 小时 {minutes:02d} 分"
            else:
                duration = f"{hours} 小时 {minutes:02d} 分" if hours else f"{minutes} 分钟"
            total = f"剩余 {duration} · {total}"
        self.quote_trend_detail.set("    ".join(updated) + f"\n{total}\n{hourly}")

    def _quote_context_menu(self, event):
        item = self.quote_table.identify_row(event.y)
        row = self.quote_rows.get(item)
        if not row or not row.get("url"):
            return
        self.quote_table.selection_set(item)
        self.quote_table.focus(item)
        menu = self.quote_menu
        menu.delete(0, "end")
        menu.add_command(label="打开商品", command=lambda: self._open_url(row["url"]))
        menu.add_command(label="价格历史", command=self._show_history)
        menu.add_separator()
        menu.add_command(label="拉黑商品", command=lambda: self._confirm_block_offer(row),
                         state="disabled" if self.blocklist_busy else "normal")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _confirm_block_offer(self, row):
        if not row or not row.get("url") or self.blocklist_busy:
            return
        title = " ".join(str(row.get("title") or row["url"]).split())[:150]
        shop = " ".join(str(row.get("shop") or "").split())[:70]
        item = f"{shop} · {title}" if shop else title
        scope = "此规格" if row.get("variant") else "此商品"
        confirmed = messagebox.askyesno(
            "拉黑商品",
            f"{item}\n\n拉黑{scope}后，它会从报价、趋势和提醒中排除。可在「商品黑名单」中恢复。",
            parent=self.window, default="no",
        )
        if confirmed:
            self._change_blocklist(row, blocked=True)

    def _show_blocklist(self):
        if self.blocklist_dialog is not None and self.blocklist_dialog.winfo_exists():
            self.blocklist_dialog.deiconify()
            self.blocklist_dialog.lift()
            self._reload_blocklist()
            return
        px = self._px
        dialog = tk.Toplevel(self.window)
        self.blocklist_dialog = dialog
        dialog.title("商品黑名单")
        dialog.transient(self.window)
        dialog.configure(background=BACKGROUND)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        screen_width, screen_height = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
        dialog.minsize(min(px(525), int(screen_width * .92)), min(px(290), int(screen_height * .82)))
        dialog.geometry(f"{min(px(710), int(screen_width * .92))}x{min(px(420), int(screen_height * .82))}")
        area = ttk.Frame(dialog, padding=px(15))
        area.pack(fill="both", expand=True)
        ttk.Label(area, text="商品黑名单", style="PageHeading.TLabel").pack(anchor="w", pady=(0, px(9)))
        footer = ttk.Frame(area)
        footer.pack(side="bottom", fill="x", pady=(px(9), 0))
        ttk.Button(footer, text="关闭", command=dialog.destroy).pack(side="right")
        self.restore_offer_button = ttk.Button(
            footer, text="恢复商品", style="Accent.TButton", command=self._restore_blocked_offer, state="disabled")
        self.restore_offer_button.pack(side="right", padx=(0, px(6)))
        self.blocklist_summary = tk.StringVar(dialog)
        ttk.Label(footer, textvariable=self.blocklist_summary, style="Muted.TLabel").pack(side="left")
        self.blocklist_table = self._table(area, BLOCKLIST_COLUMNS)
        self.blocklist_table.configure(style="Compact.Treeview")
        self.blocklist_table.bind("<<TreeviewSelect>>", self._blocklist_selection)
        self._reload_blocklist()

    def _reload_blocklist(self):
        if self.blocklist_dialog is None or not self.blocklist_dialog.winfo_exists():
            return
        try:
            rows = self.api.blocked_offers()
        except Exception:
            self.blocklist_table.delete(*self.blocklist_table.get_children())
            self.blocklist_rows = {}
            self.blocklist_summary.set("读取商品黑名单失败")
            self._blocklist_selection()
            return

        def key(row):
            return row["url"], row.get("variant") or ""

        def values(row):
            raw_time = row.get("blocked_at")
            timestamp = beijing_time(raw_time)
            scope = f"规格 {row['variant']}" if row.get("variant") else "整件商品"
            return (row.get("title") or row["url"], scope,
                    row.get("shop") or "—", timestamp.strftime("%Y-%m-%d %H:%M:%S") if timestamp else raw_time or "—")

        selected = self._selected(self.blocklist_table, self.blocklist_rows)
        self.blocklist_rows = self._update_table(self.blocklist_table, rows, key(selected) if selected else None,
                                                key, values)
        self.blocklist_summary.set(f"共 {len(rows)} 项" if rows else "黑名单为空")
        self._blocklist_selection()

    def _blocklist_selection(self, _=None):
        row = self._selected(self.blocklist_table, self.blocklist_rows)
        self.restore_offer_button.configure(state="normal" if row and not self.blocklist_busy else "disabled")

    def _restore_blocked_offer(self):
        row = self._selected(self.blocklist_table, self.blocklist_rows)
        if row:
            self._change_blocklist(row, blocked=False)

    def _change_blocklist(self, row, *, blocked):
        if self.blocklist_busy:
            return
        self.blocklist_busy = True
        self._quote_selection()
        if self.blocklist_dialog is not None and self.blocklist_dialog.winfo_exists():
            self._blocklist_selection()
        self._show_activity("正在保存商品黑名单…", ACCENT)
        Thread(target=self._save_blocklist_worker, args=(row, blocked), daemon=True).start()

    def _save_blocklist_worker(self, row, blocked):
        try:
            self.api.set_offer_blocked(row, blocked=blocked)
        except Exception as exc:
            self.events.put(("blocklist_error", str(exc)))
        else:
            self.events.put(("blocklist_saved", blocked))

    def _finish_blocklist(self, kind, result):
        self.blocklist_busy = False
        self._quote_selection()
        self._reload_blocklist()
        if kind == "blocklist_error":
            self._show_activity(f"保存商品黑名单失败 · {result}", ERROR)
            if self.blocklist_dialog is not None and self.blocklist_dialog.winfo_exists():
                messagebox.showerror("保存商品黑名单失败", result, parent=self.blocklist_dialog)
            return
        self.trend.reload()
        try:
            self._reload_quotes()
        except Exception as exc:
            self._show_activity(f"黑名单已保存 · 读取报价失败 · {exc}", ERROR)
            return
        if self.tabs.select() == str(self.history_page):
            self.history_page.reload(reset=False)
        self._reload_alerts(reload_settings=False)
        self._show_activity("商品已拉黑 · 可从黑名单恢复" if result else "已解除此条拉黑", ACCENT)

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
        if not row:
            self.alert_detail.set("")
            return
        windows_status = row.get("delivery") or "暂无发送记录"
        email_status = row.get("email_delivery") or "暂无发送记录"
        if email_error := row.get("email_error"):
            email_status += f" · {email_error}"
        channels = f"Windows 通知 · {windows_status}    邮件 · {email_status}"
        self.alert_detail.set("\n".join(filter(None, (row.get("reason"), channels))))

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
        screen_width = dialog.winfo_screenwidth()
        dialog.minsize(min(self._px(645), round(screen_width * .93)), self._px(280))
        dialog.geometry(f"{min(self._px(820), round(screen_width * .93))}x{self._px(430)}")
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
                           product_update_label(sample, "未记录"),
                           sample.get("observed_change_at") or "—",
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
        self.platform_refresh_requested = False
        self.last_started = monotonic()
        self.refresh_button.configure(state="disabled", text="采样中…")
        self.next_refresh.set("正在采样")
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
        quotes_reported = False
        try:
            while True:
                kind, message = self.events.get_nowait()
                if kind in ("import_error", "imported"):
                    self._finish_import(kind, message)
                    continue
                if kind in ("alert_settings_error", "alert_settings_saved"):
                    self._finish_alert_preferences(kind, message)
                    continue
                if kind in ("blocklist_error", "blocklist_saved"):
                    self._finish_blocklist(kind, message)
                    continue
                self._show_activity(message, ERROR if kind == "refresh_error" else ACCENT)
                if kind == "report":
                    quotes_reported = True
                if kind in ("done", "refresh_error"):
                    self.refreshing = False
                    self.refresh_button.configure(state="normal", text="立即刷新")
                    self._reload_saved()
                    quotes_reported = False
                    if self.refresh_requested or self.platform_refresh_requested:
                        self._start_refresh()
        except Empty:
            pass
        # Show newly committed shop results on the next UI tick. The polling fallback
        # covers clock changes, detail checks and scans run in another window.
        if self.quote_table.winfo_ismapped() and self.last_quote_poll is not None:
            active = self.refreshing or (self.quote_round and self.quote_round["completed_at"] is None)
            interval = 0.5 if active else 3
            if quotes_reported or monotonic() - self.last_quote_poll >= interval:
                try:
                    self._reload_quotes()
                except Exception as exc:
                    self._show_activity(f"读取本地报价失败 · {exc}", ERROR)
        if self.alert_table.winfo_ismapped() and monotonic() - self.last_alert_poll >= 3:
            self._reload_alerts(reload_settings=False)
        self._update_refresh_schedule()
        self.window.after(200, self._tick)

    def _update_refresh_schedule(self):
        if self.refreshing:
            text = "正在采样"
        elif not self.automatic.get():
            text = "自动刷新已暂停"
        elif self.last_started is None:
            text = "等待首次采样"
        else:
            remaining = self.scan_interval_minutes * 60 - (monotonic() - self.last_started)
            if remaining <= 0:
                self._start_refresh()
                return
            minutes, seconds = divmod(ceil(remaining), 60)
            hours, minutes = divmod(minutes, 60)
            countdown = f"{minutes:02d}:{seconds:02d}"
            if hours:
                countdown = f"{hours:02d}:{countdown}"
            text = f"距下次刷新 {countdown}"
        if self.next_refresh.get() != text:
            self.next_refresh.set(text)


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
