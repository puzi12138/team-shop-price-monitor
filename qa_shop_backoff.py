"""Exercise public catalogue transfer and rate limits."""

import gzip
import io
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.request import Request

from public_fetch import CATALOG_PAUSE_SECONDS, LDXP_REQUEST_INTERVAL, PublicFetch


CATALOGUE = "https://wzyp.cn/shopApi/Shop/goodsList"
OTHER_STORE = "https://www.16688.com.cn/shopApi/goods/list"
LIMIT_HEADERS = {"Content-Type": "text/html; charset=utf-8", "X-Tengine-Error": "denied by http_ratelimit"}


def response(url, headers, body=b"<html></html>"):
    result = io.BytesIO(body)
    result.url = url
    result.headers = headers
    return result


class CatalogBackoffTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        fake_time = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=lambda _: None)
        dns_answer = [(None, None, None, "", ("1.1.1.1", 443))]
        self.enterContext(patch("public_fetch.time", fake_time))
        self.enterContext(patch("public_fetch.socket.getaddrinfo", return_value=dns_answer))
        self.paused = {}
        self.fetch = PublicFetch(lambda host: self.paused.get(host, 0), self.paused.__setitem__)
        self.fetch.opener = Mock()

    def test_first_block_pauses_only_that_host_and_expires(self):
        self.fetch.opener.open.return_value = response(CATALOGUE, LIMIT_HEADERS)
        with self.assertRaisesRegex(RuntimeError, "目录暂时限流"):
            self.fetch(CATALOGUE, {"token": "first"})
        self.assertEqual(self.paused["wzyp.cn"], self.now + CATALOG_PAUSE_SECONDS)
        with self.assertRaisesRegex(RuntimeError, "暂停请求"):
            self.fetch(CATALOGUE, {"token": "second"})
        self.fetch.opener.open.assert_called_once()

        self.fetch.opener.open.return_value = response(OTHER_STORE, {"Content-Type": "application/json"}, b"{}")
        self.assertEqual(self.fetch(OTHER_STORE, {"shop_no": "S123"})[2], b"{}")
        self.now += CATALOG_PAUSE_SECONDS + 1
        self.fetch.opener.open.return_value = response(CATALOGUE, {"Content-Type": "application/json"}, b"{}")
        self.assertEqual(self.fetch(CATALOGUE, {"token": "second"})[2], b"{}")

    def test_preserves_longer_retry_after(self):
        self.fetch.opener.open.return_value = response(CATALOGUE, dict(LIMIT_HEADERS, **{"Retry-After": "300"}))
        with self.assertRaises(RuntimeError):
            self.fetch(CATALOGUE, {"token": "first"})
        self.assertEqual(self.paused, {"wzyp.cn": self.now + 300})

    def test_chain_spacing_shared_across_storefronts_and_separate_from_other_hosts(self):
        def elapse(seconds):
            self.now += seconds

        with patch('public_fetch.time.sleep', side_effect=elapse) as wait:
            self.fetch.check(CATALOGUE)
            self.fetch.check(OTHER_STORE)
            wait.assert_not_called()
            self.fetch.check('https://www.wzyp.cn/shop/example')
            wait.assert_called_once_with(LDXP_REQUEST_INTERVAL)
            self.assertEqual(self.now, 1_800_000_000.0 + LDXP_REQUEST_INTERVAL)

    def test_platform_filter_rechecks_before_redirect_and_after_waiting(self):
        enabled = False
        self.fetch.allow_url = lambda url: enabled or "16688.com.cn" not in url
        redirected = Request("https://example.org/shop/start")
        with patch("public_fetch.socket.getaddrinfo") as dns:
            with self.assertRaisesRegex(RuntimeError, "采样已关闭"):
                self.fetch(OTHER_STORE)
            with self.assertRaisesRegex(RuntimeError, "采样已关闭"):
                self.fetch.redirect_request(redirected, None, 302, "Found", {}, OTHER_STORE)
            dns.assert_not_called()

        enabled = True
        self.fetch.check(OTHER_STORE)
        original_slot = self.fetch.last_access["www.16688.com.cn"]

        def disable_while_waiting(seconds):
            nonlocal enabled
            enabled = False
            self.now += seconds

        with patch("public_fetch.time.sleep", side_effect=disable_while_waiting):
            with self.assertRaisesRegex(RuntimeError, "采样已关闭"):
                self.fetch(OTHER_STORE)
        self.fetch.opener.open.assert_not_called()
        self.assertEqual(self.fetch.last_access["www.16688.com.cn"], original_slot)

    def test_ordinary_html_keeps_existing_behavior(self):
        for url, data, headers in (
            (CATALOGUE, {"token": "first"}, {"Content-Type": "text/html"}),
            (CATALOGUE, {"token": "first"}, {"Content-Type": "application/json", "X-Tengine-Error": LIMIT_HEADERS["X-Tengine-Error"]}),
            (CATALOGUE, None, LIMIT_HEADERS),
            ("https://wzyp.cn/shop/first", None, LIMIT_HEADERS),
            (OTHER_STORE, {"shop_no": "S123"}, LIMIT_HEADERS),
        ):
            with self.subTest(url=url, data=data, headers=headers):
                self.fetch.opener.open.return_value = response(url, headers)
                self.assertEqual(self.fetch(url, data)[2], b"<html></html>")
        self.assertEqual(self.paused, {})

    def test_compressed_catalogue_response_is_decoded(self):
        headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
        body = b'{"data":{"list":[]}}'
        self.fetch.opener.open.return_value = response(CATALOGUE, headers, gzip.compress(body))
        self.assertEqual(self.fetch(CATALOGUE, {"token": "first"}), (CATALOGUE, "application/json", body))
        request = self.fetch.opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Accept-encoding"), "gzip")

    def test_compressed_response_has_bounded_transfer_and_expansion(self):
        headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
        self.fetch.limit = 32
        for body, detail in (
            (bytes(self.fetch.limit + 1), "单页超过读取上限"),
            (gzip.compress(b" " * 1024), "单页解压后超过读取上限"),
            (b"invalid gzip", "无法解压页面响应"),
        ):
            with self.subTest(detail=detail):
                self.fetch.opener.open.return_value = response(CATALOGUE, headers, body)
                with self.assertRaisesRegex(ValueError, detail):
                    self.fetch(CATALOGUE, {"token": "first"})

    def test_waiting_chain_workers_share_a_slot_while_other_platform_can_read(self):
        waiting = threading.Event()
        release = threading.Event()
        granted = {}

        def check(url):
            self.fetch.check(url)
            granted[url] = time.monotonic()

        def pause(seconds):
            waiting.set()
            if not release.wait(3):
                raise TimeoutError("test did not release waiting request")
            time.sleep(seconds)

        clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=pause)
        with patch("public_fetch.time", clock), patch("public_fetch.LDXP_REQUEST_INTERVAL", 0.08):
            self.fetch.check(CATALOGUE)
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(check, CATALOGUE)
                try:
                    self.assertTrue(waiting.wait(2))
                    alias = "https://www.wzyp.cn/shop/second"
                    second = pool.submit(check, alias)
                    other = pool.submit(self.fetch.check, OTHER_STORE)
                    self.assertEqual(other.result(timeout=2), OTHER_STORE)
                    self.assertFalse(first.done())
                    self.assertFalse(second.done())
                finally:
                    release.set()
                first.result(timeout=2)
                second.result(timeout=2)
                self.assertGreaterEqual(granted[alias] - granted[CATALOGUE], 0.07)
                self.assertEqual(set(self.fetch.last_access), {"wzyp.cn", "www.16688.com.cn"})

    def test_normal_interval_is_shorter_until_platform_reports_a_limit(self):
        from tempfile import TemporaryDirectory
        from monitor_core import Monitor

        with TemporaryDirectory() as folder:
            monitor = Monitor(folder, starter_shops=())
            self.assertEqual(monitor.interval_for("wzyp.cn"), 2.0)
            monitor.delay_host("wzyp.cn", time.time() + 60)
            restarted = Monitor(folder, starter_shops=())
            self.assertEqual(restarted.interval_for("wzyp.cn"), 3.0)

    def test_expired_old_cooldown_does_not_force_slow_interval(self):
        from tempfile import TemporaryDirectory
        from monitor_core import Monitor

        with TemporaryDirectory() as folder:
            monitor = Monitor(folder, starter_shops=())
            monitor.delay_host("wzyp.cn", time.time() - 1)
            restarted = Monitor(folder, starter_shops=())
            self.assertEqual(restarted.interval_for("wzyp.cn"), 2.0)

    def test_recovery_needs_fresh_catalogue_after_a_full_quiet_day(self):
        from datetime import datetime, timezone
        from tempfile import TemporaryDirectory
        from monitor_core import LDXP_RECOVERY_SECONDS, Monitor

        clock = lambda: datetime.fromtimestamp(self.now, timezone.utc)
        with TemporaryDirectory() as folder:
            monitor = Monitor(folder, starter_shops=(), clock=clock)
            scope = "https://ldxp.cn/shop/Test"
            rows = [dict(title="普通商品")]
            until = self.now + 600
            monitor.delay_host("www.wzyp.cn", until)
            self.now = until + LDXP_RECOVERY_SECONDS - 1
            monitor._record(scope, "Test", rows, [], next_page=1)
            self.assertEqual(monitor.interval_for("wzyp.cn"), 3.0)
            self.now += 1
            monitor = Monitor(folder, starter_shops=(), clock=clock)
            monitor._record(scope, "Test", [], [], next_page=1)
            monitor._record(scope, "Test", rows, [], next_page=1, failed=True)
            monitor._record(scope, "Test", rows, [], next_page=1, supplement=True)
            monitor._record("https://catfk.com/shop/Test", "Test", rows, [], next_page=1)
            self.assertEqual(monitor.interval_for("ldxp.cn"), 3.0)
            monitor._record(scope, "Test", rows, [], next_page=1)
            self.assertEqual(monitor.interval_for("wzyp.cn"), 2.0)
            monitor.delay_host("ldxp.cn", self.now + 3600)
            monitor._record(scope, "Test", rows, [], next_page=1)
            self.assertEqual(monitor.cooldown("wzyp.cn"), self.now + 3600)
            self.assertEqual(monitor.interval_for("ldxp.cn"), 3.0)
