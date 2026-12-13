"""A browsable view of locally persisted price samples."""

from datetime import datetime, timedelta, timezone
import tkinter as tk
from tkinter import ttk

from catalog_rules import TIER_LABELS


BEIJING = timezone(timedelta(hours=8))
PAGE_SIZE = 200
PERIODS = {
    "近10小时": 10, "近24小时": 24, "近2天": 48, "近3天": 72,
    "近4天": 96, "近5天": 120, "近7天": 168, "近14天": 336,
}
ALL_TIERS = "全部类别"
TIER_VALUES = {name: tier for tier, name in TIER_LABELS.items()}
TIERS = {ALL_TIERS: None, **TIER_VALUES}
SOURCES = {"全部来源": None, "店铺": "店铺", "PriceAI": "PriceAI", "PriceMemo": "PriceMemo"}
STOCKS = {"全部库存": "all", "有货": "in", "缺货": "out", "库存未知": "unknown"}


def beijing_time(value):
    try:
        moment = datetime.fromisoformat(str(value or "").strip())
        return moment.astimezone(BEIJING) if moment.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def product_update_label(row, empty="未提供"):
    moment = beijing_time(row.get("product_updated_at"))
    return f"{moment:%Y-%m-%d %H:%M:%S}" if moment else empty


def _stock_label(value):
    if value is True:
        return "有货"
    if value is False:
        return "缺货"
    return "库存未知"


def _price(row, field):
    value = row.get(field)
    if value in (None, ""):
        return "—"
    currency = str(row.get("currency") or "").upper()
    symbol = {"CNY": "¥", "RMB": "¥", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "JP¥",
              "HKD": "HK$", "TWD": "NT$"}.get(currency, "")
    return f"{symbol}{value}" if symbol else f"{value} {currency}".strip()


def _total(row):
    if row.get("total_price") is None and row.get("price"):
        return f"{_price(row, 'price')}（旧单价）"
    return _price(row, "total_price")


class PriceHistoryView(ttk.Frame):
    """Show saved samples independently from the current-round quote table."""

    columns = (
        ("checked_at", "采样时间（北京）", 150, "center"),
        ("tier", "类别", 60, "center"),
        ("total", "总价", 120, "e"),
        ("hourly", "每小时估价", 100, "e"),
        ("title", "商品", 308, "w"),
        ("stock", "采样库存", 86, "center"),
        ("shop", "店铺", 124, "w"),
        ("source", "来源", 94, "center"),
        ("product_updated_at", "商品更新时间（北京）", 180, "center"),
        ("observed_change_at", "本机记录变动（北京）", 180, "center"),
    )

    def __init__(self, parent, api, px, open_url):
        super().__init__(parent, padding=px(12))
        self.api = api
        self.px = px
        self.open_url = open_url
        self.period = tk.StringVar(self, value="近14天")
        self.tier = tk.StringVar(self, value=ALL_TIERS)
        self.source = tk.StringVar(self, value="全部来源")
        self.stock = tk.StringVar(self, value="全部库存")
        self.search = tk.StringVar(self)
        self.summary = tk.StringVar(self, value="读取本地记录…")
        self.detail = tk.StringVar(self)
        self.cursors = [None]
        self.next_cursor = None
        self.search_job = None
        self.rows = {}
        self._build()
        for variable in (self.period, self.tier, self.source, self.stock):
            variable.trace_add("write", self.reload)
        self.search.trace_add("write", self._queue_search)
        self.bind("<Destroy>", self._cancel_search)
        self.search_job = self.after_idle(self.reload)

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        border = ttk.Frame(self, style="CardBorder.TFrame", padding=1)
        border.grid(row=0, column=0, sticky="ew", pady=(0, self.px(10)))
        card = ttk.Frame(border, style="Card.TFrame", padding=(self.px(11), self.px(8)))
        card.pack(fill="x")
        heading = ttk.Frame(card, style="Card.TFrame")
        heading.pack(fill="x", pady=(0, self.px(8)))
        heading.columnconfigure(0, weight=1)
        ttk.Label(heading, text="本地价格记录", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(heading, text="自动保存 · 保留近 14 天", style="CardMuted.TLabel").grid(row=0, column=1, sticky="e")
        toolbar = ttk.Frame(card, style="Card.TFrame")
        toolbar.pack(fill="x")
        filter_groups = (
            self._select(toolbar, "采样范围", self.period, PERIODS, 0, 9),
            self._select(toolbar, "类别", self.tier, TIERS, 1, 8),
            self._select(toolbar, "来源", self.source, SOURCES, 2, 10),
            self._select(toolbar, "库存", self.stock, STOCKS, 3, 8),
        )
        search_group = ttk.Frame(toolbar, style="Card.TFrame")
        ttk.Label(search_group, text="搜索商品或店铺", style="CardMuted.TLabel").pack(anchor="w", pady=(0, self.px(3)))
        search = ttk.Entry(search_group, textvariable=self.search, width=14)
        search.pack(fill="x")
        search.bind("<Return>", self.reload)
        search_group.grid(row=0, column=4, sticky="ew")
        toolbar.columnconfigure(4, weight=1)

        def arrange_filters(event):
            required = sum(group.winfo_reqwidth() + self.px(9) for group in filter_groups) + search_group.winfo_reqwidth()
            if event.width < required:
                search_group.grid_configure(row=1, column=0, columnspan=5, pady=(self.px(7), 0))
            else:
                search_group.grid_configure(row=0, column=4, columnspan=1, pady=0)

        toolbar.bind("<Configure>", arrange_filters)

        panel = ttk.Frame(self, style="CardBorder.TFrame", padding=1)
        panel.grid(row=1, column=0, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(panel, columns=[c[0] for c in self.columns], show="headings", selectmode="browse")
        vertical = ttk.Scrollbar(panel, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(panel, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        for key, label, width, anchor in self.columns:
            self.table.heading(key, text=label, anchor=anchor)
            self.table.column(key, width=self.px(width), minwidth=self.px(135 if key == "title" else width),
                              anchor=anchor, stretch=key == "title")
        self.table.tag_configure("alternate", background="#F7F9FC")
        self.table.tag_configure("unconfirmed", foreground="#526279")
        self.table.bind("<<TreeviewSelect>>", self._selection)
        self.table.bind("<Double-Button-1>", self._open_clicked)
        self.table.bind("<Return>", lambda _event: self._open_selected())

        footer = ttk.Frame(self)
        footer.grid(row=2, column=0, sticky="ew", pady=(self.px(8), 0))
        self.previous_button = ttk.Button(footer, text="上一页", command=self._previous)
        self.previous_button.pack(side="left")
        self.next_button = ttk.Button(footer, text="下一页", command=self._next)
        self.next_button.pack(side="left", padx=(self.px(6), 0))
        self.open_button = ttk.Button(footer, text="打开商品", command=self._open_selected, state="disabled")
        self.open_button.pack(side="right")
        ttk.Label(footer, textvariable=self.summary, style="Muted.TLabel").pack(side="left", padx=self.px(10))
        detail = ttk.Label(self, textvariable=self.detail, style="Muted.TLabel", justify="left")
        detail.grid(row=3, column=0, sticky="ew", pady=(self.px(5), 0))
        self.bind("<Configure>", lambda event: detail.configure(wraplength=max(self.px(190), event.width - self.px(24))))

    def _select(self, toolbar, label, variable, values, column, width):
        group = ttk.Frame(toolbar, style="Card.TFrame")
        group.grid(row=0, column=column, sticky="w", padx=(0, self.px(9)))
        ttk.Label(group, text=label, style="CardMuted.TLabel").pack(anchor="w", pady=(0, self.px(3)))
        ttk.Combobox(group, textvariable=variable, values=tuple(values), state="readonly", width=width).pack()
        return group

    def _queue_search(self, *_):
        self._cancel_search()
        self.previous_button.configure(state="disabled")
        self.next_button.configure(state="disabled")
        self.search_job = self.after(180, self.reload)

    def _cancel_search(self, _event=None):
        if self.search_job is not None:
            self.after_cancel(self.search_job)
            self.search_job = None

    def _selected(self):
        selected = self.table.selection()
        return self.rows.get(selected[0]) if selected else None

    def _selection(self, *_):
        row = self._selected()
        self.open_button.configure(state="normal" if row and row.get("url") else "disabled")
        self.detail.set(
            " · ".join(filter(None, (row.get("shop"), row.get("title"),
                                     f"商品更新时间（北京） {product_update_label(row, '未记录')}",
                                     f"本机记录变动 {row.get('observed_change_at') or '未记录'}")))
            if row else ""
        )

    def _open_selected(self):
        row = self._selected()
        if row and row.get("url"):
            self.open_url(row["url"])

    def _open_clicked(self, event):
        row = self.rows.get(self.table.identify_row(event.y))
        if row and row.get("url"):
            self.open_url(row["url"])

    def reload(self, *_, reset=True):
        if reset or self.search_job is not None:
            self.cursors = [None]
        self._cancel_search()
        self._show_page(preserve_selection=not reset)

    def _show_page(self, *, preserve_selection=False):
        selected = self._selected() if preserve_selection else None
        self.table.delete(*self.table.get_children())
        self.rows = {}
        self.next_cursor = None
        try:
            rows = self.api.saved_history(hours=PERIODS[self.period.get()], tier=TIERS[self.tier.get()],
                                          source=SOURCES[self.source.get()], stock=STOCKS[self.stock.get()],
                                          search=self.search.get(), before=self.cursors[-1], limit=PAGE_SIZE + 1)
        except Exception as exc:
            self.summary.set(f"读取本地记录失败 · {exc}")
        else:
            if len(rows) > PAGE_SIZE:
                last = rows[PAGE_SIZE - 1]
                self.next_cursor = (last["checked_at"], last["offer_id"])
            rows = rows[:PAGE_SIZE]
            self._render_rows(rows, selected)
            offset = (len(self.cursors) - 1) * PAGE_SIZE
            number = f"{offset + 1}–{offset + len(rows)}" if len(rows) > 1 else str(offset + 1)
            self.summary.set(f"显示第 {number} 条" if rows else "所选条件暂无价格记录")
        if self.table.selection():
            self.table.see(self.table.selection()[0])
        else:
            self.table.yview_moveto(0)
        self.previous_button.configure(state="normal" if len(self.cursors) > 1 else "disabled")
        self.next_button.configure(state="normal" if self.next_cursor else "disabled")
        self._selection()

    def _render_rows(self, rows, selected):
        for index, row in enumerate(rows):
            tags = ("alternate",) if index % 2 else ()
            if row.get("stock") is not True:
                tags += ("unconfirmed",)
            values = (row["checked_at"], TIER_LABELS.get(row.get("tier"), "—"),
                      _total(row), _price(row, "hourly_price"), row.get("title") or "—",
                      _stock_label(row.get("stock")), row.get("shop") or "—", row.get("source") or "—",
                      product_update_label(row, "未记录"), row.get("observed_change_at") or "—")
            item = self.table.insert("", "end", values=values, tags=tags)
            self.rows[item] = row
            if selected and row["offer_id"] == selected["offer_id"] and row["checked_at"] == selected["checked_at"]:
                self.table.selection_set(item)
                self.table.focus(item)

    def _previous(self):
        if len(self.cursors) > 1:
            self.cursors.pop()
            self._show_page()

    def _next(self):
        if self.next_cursor:
            self.cursors.append(self.next_cursor)
            self._show_page()
