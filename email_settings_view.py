"""Configure the local SMTP channel from the price-alert page."""

from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import ttk


TLS_OPTIONS = {"SSL/TLS": "ssl", "STARTTLS": "starttls"}


def _configured(preferences):
    return all(preferences.get(key) for key in ("recipient", "sender", "host", "has_secret"))


class EmailSettingsPanel(ttk.Frame):
    def __init__(self, parent, api, px, *, dialog_parent=None):
        super().__init__(parent, style="CardBorder.TFrame", padding=1)
        self.api = api
        self.px = px
        self.dialog_parent = dialog_parent or self.winfo_toplevel()
        self.dialog = None
        self.summary = tk.StringVar(self, value="正在读取邮件设置…")

        card = ttk.Frame(self, style="Card.TFrame", padding=(px(13), px(9)))
        card.pack(fill="both", expand=True)
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="到价邮件", style="Section.TLabel").grid(
            row=0, column=0, sticky="w")
        status = ttk.Label(card, textvariable=self.summary, style="CardMuted.TLabel",
                           wraplength=px(180), justify="left")
        status.grid(row=1, column=0, sticky="w", pady=(px(3), 0))
        self.settings_button = ttk.Button(card, text="邮件设置", command=self.show_settings)
        self.settings_button.grid(row=0, column=1, rowspan=2, sticky="e", padx=(px(12), 0))
        card.bind("<Configure>", lambda event: status.configure(
            wraplength=max(px(120), event.width - self.settings_button.winfo_reqwidth() - px(38))))

    def reload(self):
        try:
            preferences = self.api.email_preferences()
        except Exception:
            self.summary.set("邮件设置读取失败")
            return
        recipient = preferences.get("recipient", "")
        if _configured(preferences):
            state = "发送至" if preferences["enabled"] else "已暂停 · 收件"
            self.summary.set(f"{state} {recipient}")
        elif recipient and preferences.get("sender"):
            self.summary.set(f"待填写发件授权码 · {recipient}")
        elif recipient:
            self.summary.set(f"待配置发件账号 · {recipient}")
        else:
            self.summary.set("待设置收发件地址")

    def show_settings(self):
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        try:
            preferences = self.api.email_preferences()
        except Exception:
            self.summary.set("邮件设置读取失败，请重试")
            return
        self.dialog = EmailSettingsDialog(self.dialog_parent, self.api, self.px, preferences, self.reload)


class EmailSettingsDialog(tk.Toplevel):
    def __init__(self, parent, api, px, preferences, on_saved):
        super().__init__(parent)
        self.withdraw()
        self.title("到价邮件设置")
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", self._close)
        self.bind("<Destroy>", self._on_destroy)
        self.api = api
        self.px = px
        self.on_saved = on_saved
        self.events = Queue()
        self.pending = None
        self.poll_job = None
        style = ttk.Style(self)
        self.configure(background=style.lookup("TFrame", "background"))
        style.configure("EmailError.TLabel", foreground=style.lookup("CardError.TLabel", "foreground") or "#9B3633")

        self.recipient = tk.StringVar(self)
        self.sender = tk.StringVar(self)
        self.host = tk.StringVar(self)
        self.port = tk.StringVar(self)
        self.security = tk.StringVar(self)
        self.password = tk.StringVar(self)
        self.enabled = tk.BooleanVar(self)
        self.secret_hint = tk.StringVar(self)
        self.feedback = tk.StringVar(self, value="保存发件设置后，可发送一封测试邮件。")
        self.last_delivery = tk.StringVar(self)
        self.inputs = []

        width = min(px(500), self.winfo_screenwidth() - px(16))
        self._build(width - px(68))
        self._load(preferences)
        self._show_status()
        self.minsize(width, 1)
        self.update_idletasks()
        height = self.winfo_reqheight()
        x = self._center(parent.winfo_rootx(), parent.winfo_width(), width, self.winfo_screenwidth())
        y = self._center(parent.winfo_rooty(), parent.winfo_height(), height, self.winfo_screenheight())
        self.geometry(f"+{x}+{y}")
        self.resizable(False, False)
        self.deiconify()
        self.grab_set()
        focus = self.recipient_entry
        if self.recipient.get():
            focus = self.password_entry if self.sender.get() and not preferences.get("has_secret") else self.sender_entry
        focus.focus_set()

    @staticmethod
    def _center(origin, parent_size, size, screen_size):
        return max(0, min(origin + (parent_size - size) // 2, screen_size - size))

    def _build(self, wrap):
        px = self.px
        content = ttk.Frame(self, padding=px(18))
        content.pack(fill="both", expand=True)
        header = ttk.Frame(content)
        header.pack(fill="x", pady=(0, px(12)))
        ttk.Label(header, text="到价邮件", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header, text="确认商品有货并达到目标价后，发送包含报价和链接的邮件。",
                  style="Muted.TLabel", wraplength=wrap, justify="left").pack(anchor="w", pady=(px(3), 0))

        border = ttk.Frame(content, style="CardBorder.TFrame", padding=1)
        border.pack(fill="x")
        form = ttk.Frame(border, style="Card.TFrame", padding=(px(14), px(10)))
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        enabled = ttk.Checkbutton(form, text="启用到价邮件", variable=self.enabled)
        enabled.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, px(7)))
        self.inputs.append(enabled)
        self.recipient_entry = self._entry(form, 1, "收件地址", self.recipient)
        self.sender_entry = self._entry(form, 2, "发件账号", self.sender)
        self.password_entry = self._entry(form, 3, "授权码", self.password, show="•")
        ttk.Label(form, textvariable=self.secret_hint, style="CardMuted.TLabel",
                  wraplength=max(px(200), wrap - px(78)), justify="left").grid(
            row=4, column=1, sticky="w", pady=(0, px(5)))
        self._entry(form, 5, "SMTP 服务器", self.host)

        ttk.Label(form, text="加密连接", style="Card.TLabel").grid(
            row=6, column=0, sticky="w", padx=(0, px(14)), pady=px(5))
        connection = ttk.Frame(form, style="Card.TFrame")
        connection.grid(row=6, column=1, sticky="ew", pady=px(5))
        security = ttk.Combobox(connection, textvariable=self.security, values=list(TLS_OPTIONS),
                                width=10, state="readonly")
        security.pack(side="left")
        ttk.Label(connection, text="端口", style="Card.TLabel").pack(side="left", padx=(px(12), px(5)))
        port = ttk.Entry(connection, textvariable=self.port, width=6)
        port.pack(side="left")
        self.inputs.extend((security, port))
        self.security_picker = security

        ttk.Label(form, text="使用 QQ 邮箱发件时，请在网页版邮箱开启 SMTP 服务并生成授权码。",
                  style="CardMuted.TLabel", wraplength=wrap, justify="left").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(px(5), 0))
        actions = ttk.Frame(content)
        actions.pack(fill="x", pady=(px(12), 0))
        self.save_button = ttk.Button(actions, text="保存设置", command=self._save, style="Accent.TButton")
        self.save_button.pack(side="left")
        self.test_button = ttk.Button(actions, text="发送测试邮件", command=self._test)
        self.test_button.pack(side="left", padx=px(7))
        ttk.Button(actions, text="关闭", command=self._close).pack(side="right")

        self.feedback_label = ttk.Label(content, textvariable=self.feedback, style="Muted.TLabel",
                                        wraplength=wrap, justify="left")
        self.feedback_label.pack(fill="x", pady=(px(8), 0))
        self.delivery_label = ttk.Label(content, textvariable=self.last_delivery, style="Muted.TLabel",
                                        wraplength=wrap, justify="left")

    def _entry(self, form, row, label, variable, **options):
        px = self.px
        ttk.Label(form, text=label, style="Card.TLabel").grid(
            row=row, column=0, sticky="w", padx=(0, px(14)), pady=px(4))
        entry = ttk.Entry(form, textvariable=variable, **options)
        entry.grid(row=row, column=1, sticky="ew", pady=px(4))
        self.inputs.append(entry)
        return entry

    def _values(self):
        return dict(recipient=self.recipient.get().strip(), sender=self.sender.get().strip(),
                    host=self.host.get().strip(), port=self.port.get().strip(),
                    security=TLS_OPTIONS[self.security.get()], enabled=self.enabled.get())

    def _load(self, preferences):
        self.recipient.set(preferences.get("recipient", ""))
        self.sender.set(preferences.get("sender", ""))
        self.host.set(preferences.get("host", "smtp.qq.com"))
        self.port.set(preferences.get("port", 465))
        security = {value: label for label, value in TLS_OPTIONS.items()}
        self.security.set(security.get(preferences.get("security", "ssl"), "SSL/TLS"))
        self.enabled.set(bool(preferences.get("enabled", False)))
        self.password.set("")
        self.saved = self._values()
        self.ready_to_test = _configured(preferences)
        self.test_button.configure(state="normal" if self.ready_to_test else "disabled")
        self.secret_hint.set("留空可沿用当前发件账号和服务器的授权码。" if preferences.get("has_secret", False)
                             else "填写发件服务提供的 SMTP 授权码或应用密码。")

    def _message(self, detail, *, error=False):
        self.feedback_label.configure(style="EmailError.TLabel" if error else "Muted.TLabel")
        self.feedback.set(detail)

    def _show_status(self):
        try:
            status = self.api.email_status()
        except Exception:
            status = {}
        if status.get("last_error"):
            detail = f"{status.get('state') or '最近发送失败'} · {status['last_error']}"
        elif status.get("last_success"):
            detail = f"最近一次 SMTP 接收 · {status['last_success']}（北京时间）"
        else:
            detail = ""
        self.last_delivery.set(detail)
        if detail:
            self.delivery_label.pack(fill="x", pady=(self.px(3), 0))
        else:
            self.delivery_label.pack_forget()

    def _save(self):
        fields = self._values()
        try:
            fields["port"] = int(fields["port"])
        except ValueError:
            self._message("请输入有效的端口号。", error=True)
            return
        fields["password"] = self.password.get() or None
        self._start("save", self.api.set_email_preferences, fields, "正在保存邮件设置…")

    def _test(self):
        if self._values() != self.saved or self.password.get():
            self._message("请先保存本次修改，再发送测试邮件。", error=True)
            return
        self._start("test", self.api.test_email, {}, "正在提交测试邮件…")

    def _start(self, task, action, fields, message):
        if self.pending is not None:
            return
        self.pending = task
        self._set_busy(True)
        self._message(message)
        Thread(target=self._worker, args=(task, action, fields), daemon=True).start()
        self.poll_job = self.after(60, self._poll)

    def _worker(self, task, action, fields):
        try:
            result = action(**fields)
        except ValueError as exc:
            self.events.put((False, str(exc)))
        except Exception:
            self.events.put((False, "无法保存本地邮件设置。" if task == "save" else "无法提交测试邮件。"))
        else:
            self.events.put((True, result))

    def _poll(self):
        self.poll_job = None
        try:
            success, result = self.events.get_nowait()
        except Empty:
            self.poll_job = self.after(60, self._poll)
            return
        task, self.pending = self.pending, None
        self._set_busy(False)
        if not success:
            self._message(result, error=True)
        elif task == "save":
            self._load(result)
            self.on_saved()
            self._message("设置已保存，下一轮采样生效。" if result["enabled"] else "设置已保存。")
            self._show_status()
        else:
            accepted, detail = result
            self._message(detail, error=not accepted)
            self._show_status()

    def _set_busy(self, busy):
        state = "disabled" if busy else "normal"
        for widget in (*self.inputs, self.save_button):
            widget.configure(state=state)
        if not busy:
            self.security_picker.configure(state="readonly")
        self.test_button.configure(state="disabled" if busy or not self.ready_to_test else "normal")

    def _close(self, _event=None):
        if self.pending is None:
            self.password.set("")
            self.destroy()

    def _on_destroy(self, event):
        if event.widget is self and self.poll_job is not None:
            self.after_cancel(self.poll_job)
            self.poll_job = None
