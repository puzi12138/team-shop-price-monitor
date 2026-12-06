"""Read public shop pages and catalogue APIs with host-level backoff."""
import gzip
import ipaddress
import json
import re
import socket
import time
import zlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from shop_catalog import PLATFORM_16688, PLATFORM_LDXP, PLATFORM_SHOP_API


CATALOG_PAUSE_SECONDS = 90
# Normal storefront reads can share a 2 second platform slot. A platform
# response that explicitly reports a limit switches the monitor back to the
# established 3 second spacing and keeps that safer setting across restarts.
LDXP_REQUEST_INTERVAL = 2.0
LDXP_LIMITED_INTERVAL = 3.0


def platform_host(host):
    if host in PLATFORM_LDXP:
        return "wzyp.cn"
    if host in PLATFORM_16688:
        return "www.16688.com.cn"
    return "catfk.com" if host == "www.catfk.com" else host


def public_url(address):
    parts = urlsplit(str(address).strip())
    host = (parts.hostname or "").rstrip(".").lower()
    if (parts.scheme not in ("http", "https") or not host or parts.username is not None
            or parts.password is not None or parts.port not in (None, 80, 443)
            or host.endswith((".localhost", ".local", ".internal", ".lan"))
            or any(ord(c) < 33 or c == "\\" for c in address)):
        raise ValueError("请输入公开的 HTTP 或 HTTPS 店铺网址")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("请输入公开的店铺域名")
    else:
        if not ip.is_global:
            raise ValueError("仅支持公网店铺地址")
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", parts.query, ""))


def retry_after(value, fallback):
    try:
        return max(1, int(value))
    except (ValueError, TypeError):
        try:
            return max(1, int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return fallback


class PublicFetch(HTTPRedirectHandler):
    limit = 8 * 1024 * 1024

    def __init__(self, cooldown, configure_cooldown, interval_for=None, *, allow_url=None):
        super().__init__()
        self.cooldown = cooldown
        self.configure_cooldown = configure_cooldown
        self.interval_for = interval_for or (lambda _host: LDXP_REQUEST_INTERVAL)
        self.allow_url = allow_url
        self.opener = build_opener(self)
        self.last_access = {}
        self.rate_locks = {}
        self.rate_locks_guard = Lock()
        self.pointer_cache = {}

    def check(self, url):
        url = public_url(url)
        self._check_platform_enabled(url)
        host = urlsplit(url).hostname
        until = self.cooldown(host)
        if until > time.time():
            raise RuntimeError(f"{host} 暂停请求至 {datetime.fromtimestamp(until):%m-%d %H:%M}")
        addresses = socket.getaddrinfo(host, urlsplit(url).port or 443, type=socket.SOCK_STREAM)
        if any(not ipaddress.ip_address(entry[4][0]).is_global for entry in addresses):
            raise ValueError("店铺域名未解析到公网地址")
        # Linked storefronts use the same platform. Space catalogue, detail and redirect requests together.
        group = platform_host(host)
        interval = self.interval_for(group) if group == "wzyp.cn" else 0.6
        with self.rate_locks_guard:
            if group not in self.rate_locks:
                self.rate_locks[group] = Lock()
            rate_lock = self.rate_locks[group]
        with rate_lock:
            previous = self.last_access.get(group)
            delay = previous + interval - time.monotonic() if previous is not None else 0
            if delay > 0:
                time.sleep(delay)
            # Settings or cooldown can change while a request waits its turn.
            self._check_platform_enabled(url)
            until = self.cooldown(host)
            if until > time.time():
                raise RuntimeError(f"{host} 暂停请求至 {datetime.fromtimestamp(until):%m-%d %H:%M}")
            self.last_access[group] = time.monotonic()
        return url

    def _check_platform_enabled(self, url):
        if self.allow_url is not None and not self.allow_url(url):
            raise RuntimeError("此店铺平台的采样已关闭")

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.check(newurl)
        if req.data and urlsplit(req.full_url).netloc != urlsplit(newurl).netloc:
            raise ValueError("店铺接口跳转到其他域名，请更新店铺网址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def _check_catalog_response(self, url, headers):
        parts = urlsplit(url)
        if parts.hostname not in PLATFORM_SHOP_API or parts.path != "/shopApi/Shop/goodsList":
            return
        content_type = headers.get("Content-Type", "").partition(";")[0].strip().lower()
        limit_error = headers.get("X-Tengine-Error", "").strip().lower()
        # The platform can explicitly report a rate limit on an HTTP 200 HTML response.
        if content_type == "text/html" and limit_error == "denied by http_ratelimit":
            duration = max(CATALOG_PAUSE_SECONDS, retry_after(headers.get("Retry-After"), CATALOG_PAUSE_SECONDS))
            until = time.time() + duration
            self.configure_cooldown(parts.hostname, until)
            raise RuntimeError(f"{parts.hostname} 店铺目录暂时限流，暂停请求至 {datetime.fromtimestamp(until):%m-%d %H:%M}")

    def __call__(self, url, json_data=None):
        pointer = json_data is None and url == "https://data.priceai.cc/latest.json"
        if pointer and self.pointer_cache.get("valid_until", 0) > time.time():
            return self.pointer_cache["response"]
        url = self.check(url)
        headers = {"User-Agent": "TeamPriceMonitor/1.0", "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
                   "Accept-Encoding": "gzip"}
        if pointer:
            headers.update(self.pointer_cache.get("validators", {}))
        data = None
        if json_data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(json_data, ensure_ascii=False).encode()
        req = Request(url, data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=12) as response:
                if json_data is not None:
                    self._check_catalog_response(url, response.headers)
                body = self._read_body(response)
                result = response.url, response.headers.get("Content-Type", ""), body
                if pointer:
                    control = response.headers.get("Cache-Control", "").lower()
                    self.pointer_cache = {}
                    if "no-store" not in control:
                        ttl = re.search(r"(?:^|,)\s*max-age=(\d+)", control)
                        age = response.headers.get("Age", "0")
                        seconds = max(0, int(ttl[1]) - int(age)) if ttl and age.isdigit() else 0
                        validators = {key: response.headers[header] for key, header in
                                      (("If-None-Match", "ETag"), ("If-Modified-Since", "Last-Modified"))
                                      if response.headers.get(header)}
                        self.pointer_cache = {"validators": validators, "response": result,
                                              "valid_until": time.time() + (0 if "no-cache" in control else seconds)}
                return result
        except HTTPError as error:
            if pointer and error.code == 304 and "response" in self.pointer_cache:
                error.close()
                return self.pointer_cache["response"]
            if error.code in (403, 429, 503):
                host = urlsplit(error.url).hostname
                duration = retry_after(error.headers.get("Retry-After"), 3600 if error.code == 429 else 900)
                until = time.time() + duration
                self.configure_cooldown(host, until)
                raise RuntimeError(f"{host} 返回 HTTP {error.code}，暂停请求至 {datetime.fromtimestamp(until):%m-%d %H:%M}") from error
            raise

    def _read_body(self, response):
        body = response.read(self.limit + 1)
        if len(body) > self.limit:
            raise ValueError("单页超过读取上限")
        if response.headers.get("Content-Encoding", "").strip().lower() == "gzip":
            try:
                with gzip.GzipFile(fileobj=BytesIO(body)) as decoded:
                    body = decoded.read(self.limit + 1)
            except (OSError, EOFError, zlib.error) as error:
                raise ValueError("无法解压页面响应") from error
            if len(body) > self.limit:
                raise ValueError("单页解压后超过读取上限")
        return body
