"""Exercise notification metadata and the Windows message loop without showing an alert."""
import ctypes as ct
from datetime import datetime, timedelta, timezone
import sys
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import windows_alerts as native


def listing(**changes):
    alert = {
        "tier": 3, "shop": "样本店铺", "title": "5x Team 三车", "price": "12.8",
        "source": "店铺", "reason": "补货", "url": "https://example.org/goods/example",
    }
    alert.update(changes)
    return alert


class AlertTests(unittest.TestCase):
    def test_expiry_and_data(self):
        now = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
        deadline = now + timedelta(minutes=6)
        quote = native._prepare(listing(expires_at=deadline.isoformat()), now)
        self.assertEqual(quote.expires, deadline.timestamp())
        self.assertIn("三车", quote.title)
        self.assertIn("¥12.80", quote.title)
        self.assertIn("样本店铺", quote.body)
        head = native._prepare(listing(tier=1, title="5x Team 头车"), now)
        self.assertIn("头车", head.title)
        plus = native._prepare(listing(tier=4, title="ChatGPT Plus 代充"), now)
        self.assertIn("Plus低价提醒", plus.title)
        self.assertEqual(native._prepare(listing(), now).expires, (now + timedelta(minutes=20)).timestamp())
        with self.assertRaises(ValueError):
            native._prepare(listing(expires_at=now.isoformat()), now)
        with self.assertRaises(ValueError):
            native._prepare(listing(expires_at="2026-12-03T10:00:00"), now)
        with self.assertRaises(ValueError):
            native._prepare(listing(url="file:///C:/foo"), now)
        symbols = native._prepare(listing(title="🚗" * 400, shop="🏪" * 400), now)
        self.assertLessEqual(len(symbols.body.encode("utf-16-le")), 510)
        self.assertIn("点击打开商品", symbols.body)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_windows_message_loop_click_expiry_and_delivery_result(self):
        events = []
        opened = []
        link_opened = Event()
        window = native._ShellWindow()
        self.addCleanup(window.close)
        self.assertTrue(window.ready.wait(2))
        self.assertFalse(window.error)

        def fake_shell(command, pointer):
            icon = ct.cast(pointer, ct.POINTER(native._NotifyIcon)).contents
            events.append((command, icon.identifier, icon.info_title, icon.info_flags))
            return True

        def can_notify(pointer):
            ct.cast(pointer, ct.POINTER(ct.c_int))[0] = native._QUERY_ACCEPTS
            return 0

        def fake_open(alert):
            opened.append(alert.url)
            link_opened.set()

        window.shell_notify = fake_shell
        window.query_state = can_notify
        with patch.object(native, "_open", side_effect=fake_open):
            first = native._prepare(listing())
            self.assertEqual(window.submit(first), (True, "已提交给 Windows"))
            identifier = events[0][1]
            self.assertEqual([e[0] for e in events], [native._ADD, native._SET_VERSION, native._MODIFY])
            self.assertEqual(events[-1][3], native._INFO_RESPECT_QUIET)
            self.assertTrue(window.post(window.window, native._ICON_EVENT, 0, (identifier << 16) | native._CLICK))
            self.assertTrue(link_opened.wait(1.5))
            self.assertEqual(opened, [first.url])
            self.assertEqual(events[-1][:2], (native._DELETE, identifier))

        soon = datetime.now(timezone.utc) + timedelta(seconds=0.7)
        self.assertTrue(window.submit(native._prepare(listing(expires_at=soon)))[0])
        second = events[-1][1]
        stop = monotonic() + 2.5
        while monotonic() < stop and events[-1][0] != native._DELETE:
            sleep(0.03)
        self.assertEqual(events[-1][:2], (native._DELETE, second))

        def quiet(pointer):
            ct.cast(pointer, ct.POINTER(ct.c_int))[0] = 6
            return 0

        window.query_state = quiet
        self.assertEqual(window.submit(native._prepare(listing())), (False, "Windows 当前暂停桌面通知"))
        self.assertEqual(events[-1][:2], (native._DELETE, second))
        window.query_state = can_notify
        window.shell_notify = lambda command, pointer: False
        self.assertEqual(window.submit(native._prepare(listing())), (False, "Windows 通知区域暂时不可用"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
