"""Read representative merchant offers from AI Price Memory's public catalogue."""
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode, urlsplit

from catalog_rules import PLUS_TIER, tier_for
from price_source import _save_state, _timestamp
from public_fetch import public_url
from shop_catalog import (BASE_16688, ITEM_16688_PATH, ITEM_SHOP_API_PATH, PLATFORM_16688,
                          PLATFORM_LDXP, product_key)


CATALOG = "https://ai.pricememo.cn/api/v1/catalog/groups"
QUERIES = {
    "头车": {"product": "chatgpt-business", "q": "头车"},
    "二车": {"product": "chatgpt-business", "q": "二车"},
    "三车": {"product": "chatgpt-business", "q": "三车"},
    "Plus": {"product": "chatgpt-plus"},
}
POLL_INTERVAL = timedelta(minutes=5)
MAX_AGE = timedelta(hours=2)
BEIJING = timezone(timedelta(hours=8))
_CACHE_LOCK = Lock()


def _shop_url(platform, token, product_url):
    """Only build storefronts for matching platform routes with a known token format."""
    parts = urlsplit(product_url)
    if platform == "16688" and parts.hostname in PLATFORM_16688:
        number = token.removeprefix("16688-")
        if ITEM_16688_PATH.fullmatch(parts.path) and re.fullmatch(r"S[0-9]{1,19}", number, re.I):
            return f"{BASE_16688}/shop/{number.upper()}"
        return ""
    if token.startswith("16688-"):
        return ""
    if not ITEM_SHOP_API_PATH.fullmatch(parts.path):
        return ""
    if platform == "ldxp" and parts.hostname in PLATFORM_LDXP:
        host = "wzyp.cn"
    elif platform in ("yunmao", "catfk") and parts.hostname in ("catfk.com", "www.catfk.com"):
        host = "catfk.com"
        token = token.removeprefix("catfk:")
    else:
        return ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", token):
        return ""
    return f"https://{host}/shop/{token}"


def _stock(offer):
    status = offer.get("stock_state") or offer.get("stock_status")
    count = offer.get("stock_count")
    if status == "out_of_stock" or (type(count) in (float, int) and count == 0):
        return False
    if status in ("in_stock", "low_stock") and offer.get("stock_confirmed") is True:
        return True
    return None


def _fresh(stamp, now):
    return stamp is not None and -timedelta(minutes=5) <= now - stamp <= MAX_AGE


def _parse_group(group, slug, now):
    if not isinstance(group, dict) or group.get("product_slug") != slug:
        return None
    offer = group.get("representative")
    if not isinstance(offer, dict):
        return None
    title = offer.get("original_name")
    if not isinstance(title, str) or not title.strip():
        return None
    tier = tier_for(title, slug)
    if not tier or (tier == PLUS_TIER) != (slug == "chatgpt-plus"):
        return None
    currency = offer.get("currency") or group.get("price_currency")
    price = offer.get("price")
    if not isinstance(currency, str) or not currency.strip() or type(price) not in (int, float, str):
        return None
    try:
        price = float(price)
        if not math.isfinite(price) or not 0 < price <= 1_000_000_000:
            return None
        address = offer.get("source_url")
        if not isinstance(address, str) or len(address) > 4096:
            return None
        public_url(address)
        url = product_key(address)
        if not url or urlsplit(url).scheme != "https":
            return None
    except (ValueError, OverflowError):
        return None
    # Group-level lowest_price and latest_observed_at may refer to a different seller.
    observed = _timestamp(offer.get("observed_at") or group.get("representative_observed_at"))
    if not _fresh(observed, now):
        return None
    platform = str(offer.get("source_platform") or "").casefold()
    token = str(offer.get("shop_token") or "").strip()
    name = str(offer.get("shop_name") or "").strip() or urlsplit(url).hostname
    shop_url = _shop_url(platform, token, url)
    row = dict(title=title.strip(), context=slug, url=url, price=price,
               currency=currency.strip().upper(), stock=_stock(offer), shop=name, shop_url=shop_url,
               source_time=observed.astimezone(timezone.utc).isoformat(), source_stale=False,
               is_16688=platform == "16688" or token.startswith("16688-"))
    if shop_url:
        row["source_id"] = f"{platform}-{shop_url.rsplit('/', 1)[1]}"
    return row


def _read_page(fetch, parameters):
    filters = dict(parameters, updated_within_hours=2, in_stock="true", limit=50)
    url = CATALOG + "?" + urlencode(filters)
    final_url, _, body = fetch(url)
    if final_url != url:
        raise ValueError("目录接口发生跳转")
    page = json.loads(body)
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise ValueError("无法识别报价目录")
    if _timestamp(page.get("snapshot_at")) is None:
        raise ValueError("目录缺少有效的快照时间")
    return page


def _cached_pages(path):
    if path is not None:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
        except (OSError, ValueError):
            pass
    return {}


def fetch_pricememo(fetch, *, cache_path=None):
    """Read each public query independently and retain the newest observation per listing."""
    path = Path(cache_path) if cache_path is not None else None
    now = datetime.now(timezone.utc)
    with _CACHE_LOCK:
        state = _cached_pages(path)
        last_poll = _timestamp(state.get("last_poll"))
        reuse = last_poll is not None and timedelta(0) <= now - last_poll < POLL_INTERVAL
        if not reuse:
            state = {"last_poll": now.isoformat(), "results": {}, "errors": []}
            for label, parameters in QUERIES.items():
                try:
                    state["results"][label] = _read_page(fetch, parameters)
                except (OSError, ValueError, RuntimeError) as error:
                    state["errors"].append(f"{label} 读取失败 · {str(error)[:160]}")
            _save_state(path, state)

    pages = state.get("results")
    if not isinstance(pages, dict) or not pages:
        raise ValueError("、".join(state.get("errors") or ["未读取到报价目录"]))
    rows = {}
    stamps = []
    notes = list(state.get("errors", []))
    for label, parameters in QUERIES.items():
        page = pages.get(label)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            continue
        stamp = _timestamp(page.get("snapshot_at"))
        if not _fresh(stamp, now):
            notes.append(f"{label} 快照超出时效")
            continue
        stamps.append(stamp)
        for group in page["items"][:50]:
            row = _parse_group(group, parameters["product"], now)
            if row is None:
                continue
            url = row["url"]
            if url not in rows or _timestamp(row["source_time"]) > _timestamp(rows[url]["source_time"]):
                rows[url] = row
    seeds = {}
    for row in rows.values():
        if reuse:
            row["snapshot_reused"] = True
        if shop_url := row["shop_url"]:
            seeds.setdefault(shop_url, dict(name=row["shop"], url=shop_url, product_url=row["url"],
                                            source_id=row["source_id"]))
    if stamps:
        notes.append(f"公开目录更新于北京时间 {max(stamps).astimezone(BEIJING):%m-%d %H:%M}")
    notes.append(f"识别 {len(seeds)} 家原店 · 跳过超过 2 小时的记录")
    return list(rows.values()), list(seeds.values()), notes
