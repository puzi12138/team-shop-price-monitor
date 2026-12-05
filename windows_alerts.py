"""Send transient Windows notifications with per-product click and expiration."""
import atexit
import ctypes as ct
from concurrent.futures import Future, TimeoutError
from ctypes import wintypes as win
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import count
import os
from queue import Empty, Queue
import sys
from threading import Event, Lock, Thread
from time import time

from catalog_rules import TIER_LABELS
from public_fetch import public_url


_SUBMIT = 0x8001
_ICON_EVENT = 0x8002
_WM_CLOSE, _WM_TIMER = 0x0010, 0x0113
_SELECT, _KEY_SELECT = 0x0400, 0x0401
_HIDE, _TIMEOUT, _CLICK = 0x0403, 0x0404, 0x0405
_ADD, _MODIFY, _DELETE, _SET_VERSION = 0, 1, 2, 4
_ICON_FLAGS, _INFO = 0x87, 0x10  # NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_SHOWTIP, NIF_INFO
_INFO_RESPECT_QUIET = 0x81  # NIIF_INFO | NIIF_RESPECT_QUIET_TIME
_QUERY_ACCEPTS = 5
_MAX_ICON_ID = 0xFFFF
_TIER_NAMES = {str(tier): label for tier, label in TIER_LABELS.items()}


@dataclass(frozen=True)
class _Message:
    title: str
    body: str
    url: str
    expires: float


def _caption(value, length):
    text = " ".join(str(value or "").replace("\0", " ").split())
    return _fit(text, length)


def _fit(text, length):
    return text.encode("utf-16-le", errors="replace")[:2 * length].decode("utf-16-le", errors="ignore")


def _prepare(alert, now=None):
    now = now or datetime.now(timezone.utc)
    expires = now + timedelta(minutes=20)
    when = alert.get("expires_at")
    if when:
        if isinstance(when, str):
            when = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if not isinstance(when, datetime) or when.utcoffset() is None:
            raise ValueError("提醒的有效时间无效")
        expires = min(expires, when)
    if expires <= now:
        raise ValueError("提醒已过期")

    url = public_url(str(alert.get("url") or ""))
    tier = _TIER_NAMES.get(str(alert.get("tier")))
    price = Decimal(str(alert.get("price")))
    if not tier or not price.is_finite() or price < 0:
        raise ValueError("提醒的车次或价格无效")
    title = _caption(f"{tier}低价提醒 · ¥{price:.2f}", 63)
    shop = _caption(alert.get("shop"), 35)
    source = _caption(alert.get("source"), 18)
    reason = _caption(alert.get("reason"), 24)
    subtitles = " · ".join(filter(None, (shop, source, reason)))
    name = _caption(alert.get("title"), 135) or "商品"
    body = "\n".join(filter(None, (subtitles, name, "点击打开商品")))
    return _Message(title, _fit(body, 255), url, expires.timestamp())


class _NotifyIcon(ct.Structure):
    _fields_ = [
        ("size", win.DWORD), ("window", win.HWND), ("identifier", win.UINT),
        ("flags", win.UINT), ("callback_message", win.UINT), ("icon", win.HICON),
        ("tooltip", ct.c_wchar * 128), ("state", win.DWORD), ("state_mask", win.DWORD),
        ("info", ct.c_wchar * 256), ("version", win.UINT), ("info_title", ct.c_wchar * 64),
        ("info_flags", win.DWORD), ("guid", win.DWORD * 4), ("balloon_icon", win.HICON),
    ]


class _WindowMessage(ct.Structure):
    _fields_ = [*win.MSG._fields_, ("private", win.DWORD)]


def _bind(library, name, result, *args):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = args
    return function


class _ShellWindow:
    def __init__(self):
        self.ready = Event()
        self.pending = Queue()
        self.error = "Windows 通知窗口正在启动"
        self.active = {}
        self.identifiers = count()
        self.window = None
        self.thread = Thread(target=self.run, name="Windows notifications", daemon=True)
        self.thread.start()

    def submit(self, alert):
        if not self.ready.wait(timeout=1.5) or self.error:
            return False, self.error or "Windows 通知窗口启动超时"
        if not self.window:
            return False, "Windows 通知窗口已关闭"
        finished = Future()
        self.pending.put((alert, finished))
        if not self.post(self.window, _SUBMIT, 0, 0):
            finished.cancel()
            return False, "Windows 通知窗口暂时不可用"
        try:
            return finished.result(timeout=1.5)
        except TimeoutError:
            if finished.cancel():
                return False, "Windows 通知队列等待超时"
            # Windows may already have accepted this submission. Retrying it
            # could duplicate the same alert, so let the outbox mark it unknown.
            raise RuntimeError("Windows 通知接收结果待确认")

    def close(self):
        if self.window:
            self.post(self.window, _WM_CLOSE, 0, 0)
            self.thread.join(timeout=0.75)

    def native(self, command, icon):
        return bool(self.shell_notify(command, ct.byref(icon)))

    def icon_data(self, identifier):
        icon = _NotifyIcon()
        icon.size = ct.sizeof(icon)
        icon.window = self.window
        icon.identifier = identifier
        return icon

    def remove(self, identifier):
        if self.active.pop(identifier, None):
            self.native(_DELETE, self.icon_data(identifier))
        if not self.active:
            self.kill_timer(self.window, 1)

    def present(self, alert):
        if alert.expires <= time():
            return False, "提醒已过期"
        state = ct.c_int()
        # Windows may suppress harmless notifications during presentations or Quiet Time.
        status = self.query_state(ct.byref(state))
        if status == 0 and state.value != _QUERY_ACCEPTS:
            return False, "Windows 当前暂停桌面通知"

        identifier = next(self.identifiers) % _MAX_ICON_ID + 1
        while identifier in self.active:
            identifier = next(self.identifiers) % _MAX_ICON_ID + 1

        icon = self.icon_data(identifier)
        icon.flags = _ICON_FLAGS
        icon.callback_message = _ICON_EVENT
        icon.icon = self.info_icon
        icon.tooltip = "二车三车价格监控"
        if not self.native(_ADD, icon):
            return False, "Windows 通知区域暂时不可用"
        self.active[identifier] = alert
        icon.version = 4
        if not self.native(_SET_VERSION, icon) or not self.set_timer(self.window, 1, 500, None):
            self.remove(identifier)
            return False, "Windows 通知初始化失败"
        if alert.expires <= time():
            self.remove(identifier)
            return False, "提醒已过期"
        icon.flags = _INFO
        icon.info = alert.body
        icon.info_title = alert.title
        icon.info_flags = _INFO_RESPECT_QUIET
        if not self.native(_MODIFY, icon):
            self.remove(identifier)
            return False, "Windows 未接收通知"
        return True, "已提交给 Windows"

    def dispatch(self):
        while True:
            try:
                alert, finished = self.pending.get_nowait()
            except Empty:
                return
            if finished.set_running_or_notify_cancel():
                try:
                    finished.set_result(self.present(alert))
                except (OSError, ValueError) as exc:
                    finished.set_result((False, f"Windows 通知出错 · {exc}"))

    def icon_event(self, message):
        identifier, event = (message >> 16) & 0xFFFF, message & 0xFFFF
        alert = self.active.get(identifier)
        if alert and event in (_CLICK, _SELECT, _KEY_SELECT):
            self.remove(identifier)
            if alert.expires > time():
                Thread(target=_open, args=(alert,), name="Open product link", daemon=True).start()
        elif alert and event in (_HIDE, _TIMEOUT) and self.transient:
            self.remove(identifier)

    def run(self):
        try:
            self.message_loop()
        except (AttributeError, OSError) as exc:
            self.error = f"Windows 通知接口不可用 · {exc}"
            self.ready.set()

    def message_loop(self):
        user = ct.WinDLL("user32", use_last_error=True)
        shell = ct.WinDLL("shell32", use_last_error=True)
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        hwnd, uint, boolean = win.HWND, win.UINT, win.BOOL
        wparam, lparam = ct.c_size_t, ct.c_ssize_t
        proc = ct.WINFUNCTYPE(lparam, hwnd, uint, wparam, lparam)

        class WindowClass(ct.Structure):
            _fields_ = [
                ("style", uint), ("procedure", proc), ("cls_extra", ct.c_int), ("window_extra", ct.c_int),
                ("instance", win.HINSTANCE), ("icon", win.HICON), ("cursor", win.HANDLE),
                ("background", win.HBRUSH), ("menu", win.LPCWSTR), ("name", win.LPCWSTR),
            ]

        register = _bind(user, "RegisterClassW", win.ATOM, ct.POINTER(WindowClass))
        unregister = _bind(user, "UnregisterClassW", boolean, win.LPCWSTR, win.HINSTANCE)
        create = _bind(user, "CreateWindowExW", hwnd, win.DWORD, win.LPCWSTR, win.LPCWSTR, win.DWORD,
                       ct.c_int, ct.c_int, ct.c_int, ct.c_int, hwnd, win.HMENU, win.HINSTANCE, ct.c_void_p)
        destroy = _bind(user, "DestroyWindow", boolean, hwnd)
        default = _bind(user, "DefWindowProcW", lparam, hwnd, uint, wparam, lparam)
        get_message = _bind(user, "GetMessageW", ct.c_int, ct.POINTER(_WindowMessage), hwnd, uint, uint)
        dispatch = _bind(user, "DispatchMessageW", lparam, ct.POINTER(_WindowMessage))
        quit_loop = _bind(user, "PostQuitMessage", None, ct.c_int)
        load_icon = _bind(user, "LoadIconW", win.HICON, win.HINSTANCE, ct.c_void_p)
        module = _bind(kernel, "GetModuleHandleW", win.HINSTANCE, win.LPCWSTR)
        self.post = _bind(user, "PostMessageW", boolean, hwnd, uint, wparam, lparam)
        self.set_timer = _bind(user, "SetTimer", wparam, hwnd, wparam, uint, ct.c_void_p)
        self.kill_timer = _bind(user, "KillTimer", boolean, hwnd, wparam)
        self.shell_notify = _bind(shell, "Shell_NotifyIconW", boolean, win.DWORD, ct.POINTER(_NotifyIcon))
        self.query_state = _bind(shell, "SHQueryUserNotificationState", ct.c_long, ct.POINTER(ct.c_int))
        self.info_icon = load_icon(None, 32516)  # IDI_INFORMATION
        self.transient = sys.getwindowsversion().build >= 22000

        @proc
        def procedure(handle, message, parameter, data):
            if message == _SUBMIT:
                self.dispatch()
            elif message == _ICON_EVENT:
                self.icon_event(data)
            elif message == _WM_TIMER:
                current = time()
                for identifier, alert in list(self.active.items()):
                    if current >= alert.expires:
                        self.remove(identifier)
            elif message == _WM_CLOSE:
                for identifier in list(self.active):
                    self.remove(identifier)
                quit_loop(0)
            else:
                return default(handle, message, parameter, data)
            return 0

        style = WindowClass()
        style.procedure = procedure
        style.instance = module(None)
        style.name = "TeamShopPriceMonitor.NotificationWindow"
        registered = register(ct.byref(style))
        if registered:
            self.window = create(0, style.name, "二车三车价格监控", 0, 0, 0, 0, 0,
                                 None, None, style.instance, None)
        self.error = "" if self.window else f"Windows 通知窗口创建失败（{ct.get_last_error()}）"
        self.ready.set()
        try:
            message = _WindowMessage()
            while self.window and get_message(ct.byref(message), None, 0, 0) > 0:
                dispatch(ct.byref(message))
        finally:
            if self.window:
                for identifier in list(self.active):
                    self.remove(identifier)
                destroy(self.window)
            self.window = None
            if registered:
                unregister(style.name, style.instance)


def _open(alert):
    if time() < alert.expires:
        try:
            os.startfile(alert.url, "open")
        except OSError:
            pass


_LOCK = Lock()
_WINDOW = None


def notify(alert):
    """Return whether Windows accepted the reminder and an honest delivery status."""
    if sys.platform != "win32":
        return False, "Windows 桌面通知不可用"
    if os.environ.get("TEAMSHOP_MONITOR_SKIP_DESKTOP_ALERTS") == "1":
        return False, "桌面通知已停用"
    try:
        prepared = _prepare(alert)
    except (ValueError, InvalidOperation, OverflowError) as exc:
        return False, str(exc) or "无法生成通知"

    global _WINDOW
    with _LOCK:
        if _WINDOW is None or not _WINDOW.thread.is_alive():
            _WINDOW = _ShellWindow()
        current = _WINDOW
    return current.submit(prepared)


@atexit.register
def _close_notifications():
    if _WINDOW is not None:
        _WINDOW.close()
