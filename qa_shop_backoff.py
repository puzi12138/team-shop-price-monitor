"""Check a merchant catalogue that returns HTTP 200 on an explicit rate limit."""

import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
