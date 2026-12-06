"""Read published merchant catalogues and product details."""

import html
import json
import math
import re
import zlib
from datetime import datetime, timezone
from functools import lru_cache
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import parse_qsl, unquote, unquote_plus, urljoin, urlsplit, urlunsplit

from catalog_rules import PLUS_TIER, is_verification_service, pricing_window, tier_for


PLATFORM_16688 = {
    "16688.com.cn", "www.16688.com.cn", "16688.store", "www.16688.store",
}
PLATFORM_LDXP = {
    "wzyp.cn", "www.wzyp.cn", "ldxp.cn", "www.ldxp.cn", "pay.ldxp.cn",
}
PLATFORM_SHOP_API = PLATFORM_LDXP | {"catfk.com", "www.catfk.com"}
BASE_16688 = "https://www.16688.com.cn"


def is_16688_offer(row):
    """Recognize the merchant platform from its source ID or exact URL host."""
    if not isinstance(row, dict):
        row = dict(row)
    if row.get("is_16688") in (True, 1, "1"):
        return True
    source = str(row.get("source_id") or "").strip().casefold()
    if source == "16688" or source.startswith("16688-"):
        return True
    for field in ("scope", "url", "product_url", "shop_url"):
        address = row.get(field)
        if isinstance(address, str) and address:
            try:
                host = urlsplit(address).hostname
            except ValueError:
                continue
            if host and host.rstrip(".").lower() in PLATFORM_16688:
                return True
    return False


DETAIL_16688 = BASE_16688 + "/shopApi/goods/detail"
PRODUCT_HOSTS = {
    "www.catfk.com": "catfk.com", "www.wzyp.cn": "wzyp.cn",
    "ldxp.cn": "pay.ldxp.cn", "www.ldxp.cn": "pay.ldxp.cn",
}
SHOP_PATH = re.compile(r"/shop/([A-Za-z0-9_-]{1,64})/?\Z", re.I)
ITEM_16688_PATH = re.compile(r"/goods/(G[0-9]{1,20})/?\Z", re.I)
ITEM_SHOP_API_PATH = re.compile(r"/item/([A-Za-z0-9_-]{1,64})/?\Z", re.I)
ITEM_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
MAX_DETAIL_REQUESTS = 8
PAGE_SIZE = 40
LDXP_PAGE_SIZE = 100
MAX_PAGES = 12
TRACKING_KEYS = {"gclid", "dclid", "fbclid", "msclkid", "yclid", "twclid", "ttclid"}
_PAGE_SIZE_PARAMETER = re.compile(r"page[\s_-]*size|每页(?:条数|记录数|商品数|数量|大小)|页宽", re.I)
_PAGE_SIZE_VALIDATION = re.compile(
    r"超过|超出|超限|大于|最多|最大|无效|非法|不合法|不支持|格式错误|范围"
    r"|out of range|must be between|must be\s*[<>≤≥]|invalid|maximum|exceeds|too large|unsupported", re.I
)
_THROTTLED = re.compile(r"限流|频繁|繁忙|稍后|too many requests|rate limit|busy|retry later", re.I)


class ChainPageSizeRejected(ValueError):
    """The original shop explicitly rejected a larger catalogue page."""


def _page_size_rejection(result):
    if not isinstance(result, dict):
        return ""
    message = _title(result.get("msg") or result.get("message"))[:120]
    if _PAGE_SIZE_PARAMETER.search(message) and _PAGE_SIZE_VALIDATION.search(message) and not _THROTTLED.search(message):
        return message
    return ""


def _http_page_size_rejection(error):
    if error.code not in (400, 422) or error.headers.get("Retry-After"):
        return ""
    try:
        body = error.read(4097)
        if len(body) > 4096:
            return ""
        if error.headers.get("Content-Encoding", "").strip().lower() == "gzip":
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            body = decoder.decompress(body, 4097)
            if not decoder.eof or len(body) > 4096:
                return ""
        return _page_size_rejection(json.loads(body))
    except (ValueError, OSError, zlib.error):
        return ""
    finally:
        error.close()


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _listed_at(value):
    stamp = _number(value)
    if stamp is None or stamp == 0:
        return None
    if stamp >= 10**12:
        stamp /= 1000
    try:
        date = datetime.fromtimestamp(stamp, timezone.utc)
    except (OSError, ValueError, OverflowError):
        return None
    return date.isoformat() if date.year >= 2000 else None


def _product_updated_at(value):
    """Normalize an explicit source product-update timestamp."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            try:
                moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if moment.tzinfo is not None and moment.year >= 2000:
                    return moment.astimezone(timezone.utc).isoformat()
            except (ValueError, OverflowError):
                return None
            return None
    return _listed_at(value)


_PRODUCT_UPDATE_KEYS = (
    "product_updated_at", "updated_at", "updatedAt", "update_time", "updateTime",
    "modified_at", "modifiedAt", "modify_time", "modifyTime", "dateModified",
    "last_updated_at", "lastUpdatedAt",
)


def _item_updated_at(item):
    for key in _PRODUCT_UPDATE_KEYS:
        if (stamp := _product_updated_at(item.get(key))) is not None:
            return stamp
    return None


def _title(value):
    return " ".join(html.unescape(str(value or "")).split())


def _url(value):
    address = str(value or "").strip()
    if any(ord(letter) <= 32 or letter == "\\" for letter in address):
        return ""
    try:
        parts = urlsplit(address)
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None and parts.port in (None, 80, 443):
            return urlunsplit(parts)
    except ValueError:
        pass
    return ""


def _route(url, pattern):
    if match := pattern.fullmatch(unquote(urlsplit(url).path)):
        return match[1]
    return ""


def _query_without_tracking(query):
    kept = []
    for term in query.split("&"):
        raw_key, _, raw_value = term.partition("=")
        key = unquote_plus(raw_key).casefold()
        if not term or key.startswith("utm_") or key in TRACKING_KEYS:
            continue
        if key == "source" and unquote_plus(raw_value).casefold() == "priceai":
            continue
        kept.append(term)
    return "&".join(kept)


def product_key(url):
    """Normalize known product links while retaining parameters that can select an offer."""
    text = str(url or "").strip()
    normalize = _product_key if len(text) <= 2048 else _product_key.__wrapped__
    return normalize(text)


@lru_cache(maxsize=8192)
def _product_key(url):
    parts = urlsplit(_url(url))
    host = parts.hostname
    if not host:
        return ""
    query = _query_without_tracking(parts.query)
    port = parts.port
    default_port = 443 if parts.scheme == "https" else 80
    address = parts.geturl()
    if port in (None, default_port):
        if host in PLATFORM_16688 and (code := _route(address, ITEM_16688_PATH)):
            return urlunsplit(("https", "www.16688.com.cn", f"/goods/{code.upper()}", query, parts.fragment))
        if host in PLATFORM_SHOP_API:
            code = _route(address, ITEM_SHOP_API_PATH)
            if not code and parts.path.casefold() in ("", "/", "/item", "/item/"):
                fields = parse_qsl(query, keep_blank_values=True)
                identity = [value for key, value in fields if key.casefold() in ("id", "commodity")]
                if len(identity) == 1 and ITEM_KEY.fullmatch(identity[0]):
                    code = identity[0]
                    query = "&".join(term for term in query.split("&")
                                     if unquote_plus(term.partition("=")[0]).casefold() not in ("id", "commodity"))
            if code:
                canonical = PRODUCT_HOSTS.get(host, host)
                return urlunsplit(("https", canonical, f"/item/{code.lower()}", query, parts.fragment))
    netloc = host if ":" not in host else f"[{host}]"
    if port not in (None, default_port):
        netloc += f":{port}"
    return urlunsplit((parts.scheme, netloc, parts.path or "/", query, parts.fragment))


def _stock(count, status, minimum=1):
    if status in ("out", "OutOfStock", "SoldOut", "Discontinued"):
        return False
    if (known := _number(count)) is not None:
        return known >= minimum
    if status in ("low", "in", "in_stock", "InStock", "LimitedAvailability") and minimum == 1:
        return True
    return None


def _payload(fetch, url, data):
    parts = urlsplit(url)
    wide_chain_page = (parts.hostname in PLATFORM_LDXP and parts.path == "/shopApi/Shop/goodsList"
                       and data.get("pageSize", 0) > PAGE_SIZE)
    try:
        final_url, _, body = fetch(url, data)
    except HTTPError as error:
        if (wide_chain_page and urlsplit(error.url).hostname == parts.hostname
                and (message := _http_page_size_rejection(error))):
            raise ChainPageSizeRejected(message) from error
        raise
    if urlsplit(final_url).hostname != parts.hostname:
        raise ValueError("店铺目录跳转到其他域名")
    try:
        result = json.loads(body)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("店铺接口未返回商品数据，可能要求网页验证") from exc
    if not isinstance(result, dict):
        raise ValueError("店铺接口返回的格式无法识别")
    if result.get("code") not in (1, "1") or not isinstance(result.get("data"), dict):
        if (wide_chain_page and result.get("code") not in (1, "1")
                and (message := _page_size_rejection(result))):
            raise ChainPageSizeRejected(message)
        message = _title(result.get("msg"))[:120]
        raise ValueError(f"店铺接口未返回公开商品数据{f'（{message}）' if message else ''}")
    return result["data"]


def _offer(item, name, shop_url, url, count, status, minimum, context="", *, allow_unpriced=False):
    title = _title(item.get("name"))
    price = _number(item.get("price"))
    if not title or not url or (price is None and not allow_unpriced and not is_verification_service(title)):
        return None
    minimum = _number(minimum) or 1
    result = {
        "title": title, "price": price, "stock": _stock(count, status, minimum),
        "url": url, "shop": name, "shop_url": shop_url, "currency": "CNY",
        "min_order_quantity": minimum,
    }
    if timestamp := _listed_at(item.get("create_time")):
        result["listed_at"] = timestamp
    if timestamp := _item_updated_at(item):
        result["product_updated_at"] = timestamp
    if context:
        result["context"] = context
    return result


def _offer_16688(item, name, shop_url, url, *, allow_unpriced=False):
    return _offer(item, name, shop_url, url, item.get("stock_available_quantity"),
                  item.get("stock_available_status"), item.get("limit_quantity"),
                  allow_unpriced=allow_unpriced)


def _offer_shop_api(item, name, shop_url, url, *, allow_unpriced=False):
    extend = item.get("extend") if isinstance(item.get("extend"), dict) else {}
    category = item.get("category") if isinstance(item.get("category"), dict) else {}
    listed = item.get("status")
    status = "out" if listed not in (None, "", 1, "1") else item.get("stock_available_status")
    count = extend.get("stock_count") if "stock_count" in extend else item.get("stock_available_quantity")
    return _offer(item, name, shop_url, url, count, status, extend.get("limit_count"),
                  _title(category.get("name")), allow_unpriced=allow_unpriced)


def _catalog_16688(url, product_url, name, fetch):
    shop_no = _route(url, SHOP_PATH)
    if not shop_no:
        product_no = _route(product_url, ITEM_16688_PATH)
        if not product_no:
            return [], ["请提供 16688 的 /shop/店铺编号 或 /goods/商品编号 链接"]
        item = _payload(fetch, DETAIL_16688, {"goods_no": product_no.upper()})
        shop_no = str(item.get("shop_no") or "")
        if item.get("goods_no") != product_no.upper() or not ITEM_KEY.fullmatch(shop_no):
            return [], ["商品详情未确认所属店铺"]
    elif not re.fullmatch(r"S\d+", shop_no, re.I):
        shop = _payload(fetch, BASE_16688 + "/shopApi/shop/detail", {"shop_no": shop_no})
        canonical = str(shop.get("shop_no") or "")
        if not re.fullmatch(r"S\d+", canonical, re.I):
            return [], ["未解析到 16688 店铺编号"]
        shop_no = canonical

    shop_no = shop_no.upper()
    shop_url = f"{BASE_16688}/shop/{shop_no}"
    payload = _payload(fetch, BASE_16688 + "/shopApi/goods/list", {"shop_no": shop_no, "sort": "default"})
    if not isinstance(payload.get("list"), list):
        return [], ["店铺目录返回的格式无法识别"]

    offers = {}
    for item in payload["list"]:
        if not isinstance(item, dict):
            continue
        goods_no = str(item.get("goods_no") or "").upper()
        if not re.fullmatch(r"G[0-9]{1,20}", goods_no) or str(item.get("shop_no") or shop_no).upper() != shop_no:
            continue
        product_url = f"{BASE_16688}/goods/{goods_no}"
        offer = _offer_16688(item, name or shop_no, shop_url, product_url)
        if offer:
            offers[goods_no] = offer

    notes = [f"读取整店目录，{len(offers)} 件公开商品"]
    needing_date = [(key, row) for key, row in offers.items()
                    if row["stock"] is not False and not row.get("listed_at")
                    and (tier := tier_for(row["title"]))
                    and (tier != PLUS_TIER or pricing_window(row["title"])[0] == "到期待核")]
    needing_date.sort(key=lambda item: (item[1]["stock"] is not True, item[1]["price"]))
    for goods_no, row in needing_date[:MAX_DETAIL_REQUESTS]:
        try:
            detail = _payload(fetch, DETAIL_16688, {"goods_no": goods_no})
        except (RuntimeError, OSError, ValueError) as exc:
            notes.append(f"商品日期读取暂停，{exc}")
            break
        if detail.get("goods_no") != goods_no or str(detail.get("shop_no")).upper() != shop_no:
            continue
        detail_title = _title(detail.get("name"))
        if is_verification_service(detail_title):
            offers[goods_no] = _offer_16688(detail, row["shop"], shop_url, row["url"], allow_unpriced=True)
        elif detail_title == row["title"]:
            if timestamp := _listed_at(detail.get("create_time")):
                row["listed_at"] = timestamp
            if timestamp := _item_updated_at(detail):
                row["product_updated_at"] = timestamp
    if len(needing_date) > MAX_DETAIL_REQUESTS:
        notes.append(f"本轮最多补充 {MAX_DETAIL_REQUESTS} 件商品的上架时间")
    return list(offers.values()), notes


def _shop_api_page(fetch, base, shop_no, page, size):
    payload = _payload(fetch, base + "/shopApi/Shop/goodsList", {
        "token": shop_no, "keywords": "", "category_id": 0, "goods_type": "card",
        "current": page, "pageSize": size,
    })
    items = payload.get("list")
    if not isinstance(items, list):
        raise ValueError("店铺目录返回的格式无法识别")
    return items, _number(payload.get("total"))


def _shop_api_offers(items, name, shop_no, base):
    shop_url = f"{base}/shop/{shop_no}"
    host = urlsplit(base).hostname
    offers = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        seller = item.get("user")
        seller_no = seller.get("token") if isinstance(seller, dict) else None
        if seller_no and seller_no != shop_no:
            continue
        key = str(item.get("goods_key") or "")
        if not ITEM_KEY.fullmatch(key):
            link = _url(item.get("link"))
            key = _route(link, ITEM_SHOP_API_PATH) if urlsplit(link).hostname == host else ""
        if not key:
            continue
        product_url = f"{base}/item/{key}"
        offer = _offer_shop_api(item, name or shop_no, shop_url, product_url)
        if offer:
            offers[key] = offer
    return offers


def _catalog_ldxp_page(seed, name, shop_no, base, fetch):
    """Read one rotating page so large catalogues do not monopolize the platform."""
    maximum = PAGE_SIZE if seed.get("ldxp_page_limit") == PAGE_SIZE else LDXP_PAGE_SIZE
    page = seed.get("next_page")
    size = seed.get("next_page_size")
    # Finish a partly read catalogue at its saved width before starting a new pass.
    if type(page) is not int or page < 2 or type(size) is not int or not 1 <= size <= maximum:
        page, size = 1, maximum
    try:
        items, total = _shop_api_page(fetch, base, shop_no, page, size)
    except ChainPageSizeRejected as error:
        seed.update(next_page=1, next_page_size=PAGE_SIZE, ldxp_page_limit=PAGE_SIZE)
        raise ChainPageSizeRejected(f"店铺拒绝 {size} 件的页宽，下轮从首页按 40 件读取（{error}）") from error
    width = min(size, len(items)) if page == 1 and items else size
    # A short/empty continuation also resets the first page width if the catalogue changed.
    has_more = len(items) >= width and (total is None or total > (page - 1) * width + len(items))
    next_page = page + 1 if has_more else 1
    seed.update(next_page=next_page, next_page_size=width)
    offers = _shop_api_offers(items, name, shop_no, base)
    summary = f"读取公开目录第 {page} 页，共 {len(offers)} 件商品"
    if total is not None:
        summary += f"，目录标注 {int(total)} 件"
    return list(offers.values()), [summary, f"下次读取第 {next_page} 页"]


def _catalog_shop_api(seed, url, product_url, name, fetch, host):
    base = "https://" + host
    shop_no = _route(url, SHOP_PATH)
    if not shop_no:
        product_no = _route(product_url, ITEM_SHOP_API_PATH)
        if not product_no:
            return [], ["请提供店铺主页或 /item/商品编号 链接"]
        detail = _payload(fetch, base + "/shopApi/Shop/goodsInfo", {"goods_key": product_no, "trade_no": ""})
        shop = detail.get("user")
        shop_no = str(shop.get("token") or "") if isinstance(shop, dict) else ""
        if not ITEM_KEY.fullmatch(shop_no):
            return [], ["商品详情未确认所属店铺"]

    if host in PLATFORM_LDXP:
        return _catalog_ldxp_page(seed, name, shop_no, base, fetch)
    offers = {}
    notes = []
    seen_pages = set()
    page = 1
    cursor = 2
    width = PAGE_SIZE
    requested_width = PAGE_SIZE
    total_pages = None
    reported_total = None
    pages_read = 0
    for _ in range(MAX_PAGES):
        try:
            items, total = _shop_api_page(fetch, base, shop_no, page, requested_width)
        except (RuntimeError, OSError, ValueError) as exc:
            if page == 1:
                raise
            notes.append(f"店铺目录第 {page} 页读取暂停，{exc}")
            cursor = page
            break
        pages_read += 1
        if page == 1:
            reported_total = total
        if not items:
            cursor = 2
            break
        page_keys = frozenset((str(item.get("goods_key") or ""), str(item.get("link") or ""))
                              for item in items if isinstance(item, dict))
        if page_keys in seen_pages:
            notes.append(f"店铺目录第 {page} 页返回重复商品")
            cursor = page
            break
        seen_pages.add(page_keys)
        offers.update(_shop_api_offers(items, name, shop_no, base))
        if page == 1:
            width = len(items)
            # Keep later offsets aligned when the shop caps the page size.
            requested_width = min(PAGE_SIZE, width)
            if reported_total is not None:
                total_pages = max(1, math.ceil(reported_total / width))
        if total_pages is not None and page >= total_pages:
            cursor = 2
            break
        if page == 1:
            saved = seed.get("next_page")
            if (seed.get("next_page_size") == width and type(saved) is int and saved >= 2
                    and (total_pages is None or saved <= total_pages)):
                page = saved
            else:
                page = 2
        else:
            page += 1
        cursor = page
    else:
        notes.append(f"本轮读取 {MAX_PAGES} 页，下轮从第 {cursor} 页继续")
    seed["next_page"] = cursor
    seed["next_page_size"] = width
    summary = f"读取公开目录 {pages_read} 页，共 {len(offers)} 件商品"
    if reported_total is not None:
        summary += f"，目录标注 {int(reported_total)} 件"
    return list(offers.values()), [summary, *notes]


class _StructuredData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.data = []
        self.buffer = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.buffer = []

    def handle_endtag(self, tag):
        if tag == "script" and self.buffer is not None:
            try:
                self.data.append(json.loads("".join(self.buffer)))
            except ValueError:
                pass
            self.buffer = None

    def handle_data(self, data):
        if self.buffer is not None:
            self.buffer.append(data)


def _typed(value, typ):
    types = value.get("@type", [])
    if isinstance(types, str):
        types = [types]
    return isinstance(types, list) and any(str(entry).rsplit("/", 1)[-1] == typ for entry in types)


def _structured_products(value):
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            if _typed(node, "Product"):
                yield node
            stack.extend(node[key] for key in ("@graph", "item", "itemListElement", "hasVariant") if key in node)


def _read_structured(url, fetch):
    final_url, content_type, body = fetch(url)
    if "json" in content_type.lower():
        data = json.loads(body)
    else:
        parser = _StructuredData()
        parser.feed(body.decode("utf-8", errors="replace"))
        data = parser.data
    return final_url, data


def _structured_offers(data, final_url, name, *, allow_unpriced=False):
    rows = {}
    offer_identities = {}
    products = list(_structured_products(data))
    page = urlsplit(product_key(final_url))
    for item in products:
        offers = item.get("offers")
        if isinstance(offers, dict):
            offers = [offers]
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if not isinstance(offer, dict) or not _typed(offer, "Offer"):
                continue
            offer_link = offer.get("url")
            link = offer_link or item.get("url")
            if item.get("hasVariant") and not offer_link:
                continue
            if not link and (len(products) != 1 or item.get("isVariantOf") or page.query or page.fragment):
                continue
            item_url = _url(urljoin(final_url, str(link or "")))
            if not item_url or urlsplit(item_url).hostname != urlsplit(final_url).hostname:
                continue
            inventory = offer.get("inventoryLevel")
            inventory = inventory.get("value") if isinstance(inventory, dict) else None
            quantity = offer.get("eligibleQuantity")
            minimum = quantity.get("minValue") if isinstance(quantity, dict) else None
            category = item.get("category")
            category = category.get("name") if isinstance(category, dict) else category
            row = _offer({"name": item.get("name"), "price": offer.get("price")}, name or urlsplit(final_url).hostname,
                         final_url, item_url, inventory, str(offer.get("availability", "")).rsplit("/", 1)[-1],
                         minimum, _title(category), allow_unpriced=allow_unpriced)
            currency = str(offer.get("priceCurrency") or "").upper()
            if row is None or (row["price"] is not None and not re.fullmatch(r"[A-Z]{3}", currency)):
                continue
            row["currency"] = currency
            if timestamp := _item_updated_at(item):
                row["product_updated_at"] = timestamp
            key = product_key(item_url)
            identity = (item.get("sku"), item.get("productID"), item.get("@id"), offer)
            if key not in rows:
                rows[key] = row
                offer_identities[key] = identity
            elif rows[key] != row or offer_identities[key] != identity:
                rows[key] = None
    return {key: row for key, row in rows.items() if row is not None}


def _catalog_structured(url, name, fetch):
    final_url, data = _read_structured(url, fetch)
    rows = _structured_offers(data, final_url, name)
    if not rows:
        return [], ["店铺未提供可读取的公开商品目录，或页面需要专用适配"]
    return list(rows.values()), [f"读取页面公开商品数据，{len(rows)} 件"]


def discover_shop(seed, fetch):
    url = _url(seed.get("url") or seed.get("product_url"))
    product_url = _url(seed.get("product_url")) or url
    name = _title(seed.get("name"))
    host = urlsplit(url).hostname
    if not url:
        return [], ["缺少店铺或商品网址"]
    if host in PLATFORM_16688:
        if urlsplit(product_url).hostname not in PLATFORM_16688:
            product_url = ""
        return _catalog_16688(url, product_url, name, fetch)
    if host in PLATFORM_SHOP_API:
        if urlsplit(product_url).hostname != host:
            product_url = ""
        return _catalog_shop_api(seed, url, product_url, name, fetch, host)
    return _catalog_structured(url, name, fetch)


def _expected_shop(quote):
    url = _url(quote.get("shop_url"))
    if code := _route(url, SHOP_PATH):
        return code.casefold()
    source_id = str(quote.get("source_id") or "")
    if match := re.fullmatch(r"(?:16688|ldxp|yunmao|catfk)-([A-Za-z0-9_-]{1,64})", source_id, re.I):
        return match[1].casefold()
    return ""


def _confirm_16688(quote, key, code, fetch):
    item = _payload(fetch, DETAIL_16688, {"goods_no": code})
    shop_no = str(item.get("shop_no") or "").upper()
    if str(item.get("goods_no") or "").upper() != code or not re.fullmatch(r"S[0-9]{1,20}", shop_no):
        return None
    shop_url = f"{BASE_16688}/shop/{shop_no}"
    expected = _expected_shop(quote)
    if expected and expected not in (shop_no.casefold(), str(item.get("shop_alias") or "").casefold()):
        return None
    return _offer_16688(item, _title(quote.get("shop")) or shop_no, shop_url, key, allow_unpriced=True)


def _confirm_shop_api(quote, host, key, code, fetch):
    base = "https://" + host
    item = _payload(fetch, base + "/shopApi/Shop/goodsInfo", {"goods_key": code, "trade_no": ""})
    merchant = item.get("user")
    token = str(merchant.get("token") or "") if isinstance(merchant, dict) else ""
    if str(item.get("goods_key") or "").lower() != code or not ITEM_KEY.fullmatch(token):
        return None
    if (expected := _expected_shop(quote)) and expected != token.casefold():
        return None
    if item.get("link") and product_key(urljoin(base, str(item["link"]))) != key:
        return None
    shop_url = f"{base}/shop/{token}"
    name = _title(merchant.get("nickname")) or _title(quote.get("shop")) or token
    return _offer_shop_api(item, name, shop_url, key, allow_unpriced=True)


def confirm_product(quote, fetch):
    """Read one offer's original page and match its product identifier and title."""
    address = _url(quote.get("url"))
    title = _title(quote.get("title"))
    key = product_key(address)
    if not key or not title:
        return None, "商品缺少可核对的原链接或标题"
    parts = urlsplit(key)
    original = urlsplit(address)
    host = original.hostname
    try:
        if host in PLATFORM_16688 or host in PLATFORM_SHOP_API:
            pattern = ITEM_16688_PATH if host in PLATFORM_16688 else ITEM_SHOP_API_PATH
            if original.port not in (None, 443 if original.scheme == "https" else 80):
                return None, "店铺商品链接使用了无法确认的端口"
            if parts.query or parts.fragment or not (code := _route(key, pattern)):
                return None, "店铺商品链接未指向可核实的单个商品"
            if host in PLATFORM_16688:
                row = _confirm_16688(quote, key, code, fetch)
            else:
                row = _confirm_shop_api(quote, host, key, code, fetch)
        else:
            final_url, data = _read_structured(address, fetch)
            if product_key(final_url) != key:
                return None, "原链接发生跳转，无法确认同一商品"
            rows = _structured_offers(data, final_url, _title(quote.get("shop")), allow_unpriced=True)
            row = rows.get(key)
    except (OSError, RuntimeError, ValueError) as error:
        return None, "原店详情读取失败，" + _title(error)[:180]
    if row is None:
        return None, "原店详情未确认同一商品或规格"
    if is_verification_service(row["title"]):
        return row, "原店商品为短信验证码或接码服务"
    if row["title"] != title:
        return None, "原店商品标题已变化"
    if row["price"] is None and row["stock"] is None:
        return None, "原店详情未提供明确标价或库存"
    if row["price"] is None:
        row["currency"] = str(quote.get("currency") or row["currency"])
        return row, "原店库存已核对，详情未提供明确标价"
    if row["stock"] is None:
        return row, "原店标价已读取，库存待核实"
    return row, "原店标价和库存已核对"
