"""Personal monitoring from the official PriceAI Price Radar snapshot."""

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlunsplit

from catalog_rules import PLUS_CONTEXTS, PLUS_TIER, tier_for
from shop_catalog import BASE_16688, ITEM_16688_PATH, ITEM_SHOP_API_PATH, PLATFORM_16688, PLATFORM_SHOP_API, product_key
from shop_import import canonical_shop


_POINTER = "https://data.priceai.cc/latest.json"
_SCHEMA = "price-radar.v1"
_TEAM = "chatgpt-team-business"
_PRESETS = {"team_car_rotation": "轮转/定时踢", "team_x5": "5x Team"}
_CONTEXT_PRIORITY = {_TEAM: 0, "team_car_rotation": 1, "team_x5": 2, **dict.fromkeys(PLUS_CONTEXTS, 0)}
_DISCOVERY_VERSION = 3
_RELATED_SLUGS = (
    *PLUS_CONTEXTS, "chatgpt-go",
    "chatgpt-pro-5x-account", "chatgpt-pro-5x", "chatgpt-pro-20x-account",
    "chatgpt-pro-500-account", "chatgpt-pro-20x", "chatgpt-pro-500",
    "chatgpt-codex-credits", "chatgpt-codex-service",
)
_BEIJING = timezone(timedelta(hours=8))
_STALE_AFTER = timedelta(hours=2)
_POLL_INTERVAL = timedelta(minutes=1)
_CATFK_HOSTS = {"catfk.com", "www.catfk.com"}
_STATE = {}
_LOCK = Lock()


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _public_url(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if any(ord(character) <= 32 or character == "\\" for character in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname and parts.username is None and parts.port in (None, 443):
            return parts
    except ValueError:
        pass
    return None


def _official_snapshot_url(url, snapshot_id):
    parts = _public_url(url)
    expected = f"/v1/snapshots/{snapshot_id}.json"
    if (
        parts is None or parts.netloc != "data.priceai.cc" or parts.path != expected
        or parts.query or parts.fragment
    ):
        raise ValueError("公开快照链接与版本不匹配")
    return url


def _read_json(fetch, url):
    final_url, _, body = fetch(url)
    if final_url != url:
        raise ValueError("公开快照地址发生跳转")
    value = json.loads(body)
    if not isinstance(value, dict) or value.get("schema_version") != _SCHEMA:
        raise ValueError("公开快照格式无法识别")
    return value


def _load_state(path):
    if path is None:
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("schema") == _SCHEMA:
            return state
    except (OSError, ValueError):
        pass
    return {}


def _save_state(path, state):
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        # The live monitor can continue with its in-memory cache.
        pass


def _update_snapshot(fetch, state):
    pointer = _read_json(fetch, _POINTER)
    snapshot_id = pointer.get("snapshot_id")
    if not isinstance(snapshot_id, str) or re.fullmatch(r"[a-zA-Z0-9_-]{10,80}", snapshot_id) is None:
        raise ValueError("公开快照缺少有效版本号")
    url = _official_snapshot_url(pointer.get("snapshot_url"), snapshot_id)
    if snapshot_id != state.get("snapshot_id") or state.get("discovery_version") != _DISCOVERY_VERSION:
        snapshot = _read_json(fetch, url)
        if snapshot.get("snapshot_id") != snapshot_id:
            raise ValueError("公开快照内容与版本不匹配")
        products = snapshot.get("products")
        if not isinstance(products, list):
            raise ValueError("公开快照缺少商品列表")
        by_slug = {product["slug"]: product for product in products
                   if isinstance(product, dict) and isinstance(product.get("slug"), str)}
        team = by_slug.get(_TEAM)
        plus = {slug: by_slug[slug] for slug in PLUS_CONTEXTS if slug in by_slug}
        related = _related_shops(by_slug, team)
        state.update(snapshot_id=snapshot_id, team=team, plus=plus, discovery_version=_DISCOVERY_VERSION,
                     related=related)
        state.pop("related_count", None)
    state["generated_at"] = pointer.get("generated_at")


def _offers(group):
    items = group.get("top_offers")
    if isinstance(items, list):
        yield from (offer for offer in items[:5] if isinstance(offer, dict))


def _groups(product):
    if not isinstance(product, dict):
        return {}
    identifier = product.get("slug") or _TEAM
    groups = {identifier: product}
    presets = product.get("presets")
    if isinstance(presets, list):
        for preset in presets[:5]:
            if isinstance(preset, dict) and isinstance(preset.get("id"), str):
                groups.setdefault(preset["id"], preset)
    return groups


def _ranked_offers(groups):
    for context, group in groups.items():
        for offer in _offers(group):
            if parts := _public_url(offer.get("url")):
                # Plus listings can link to different specifications of one product.
                if context not in PLUS_CONTEXTS:
                    parts = parts._replace(fragment="")
                yield context, group, offer, urlunsplit(parts)


def _related_shops(by_slug, team):
    known = {seed["url"] for _, _, offer, url in _ranked_offers(_groups(team))
             if (seed := _shop_seed(offer, url)) is not None}
    related = {}
    for slug in _RELATED_SLUGS:
        for _, _, offer, url in _ranked_offers(_groups(by_slug.get(slug))):
            seed = _shop_seed(offer, url)
            if seed and seed["url"] not in known:
                related.setdefault(seed["url"], seed)
    return list(related.values())


def _stock(offer, seen_at, snapshot_at, now):
    if snapshot_at is None or seen_at is None or now - min(snapshot_at, seen_at) > _STALE_AFTER:
        return None, True
    if max(snapshot_at, seen_at) - now > timedelta(minutes=5):
        return None, True
    expires = _timestamp(offer.get("expires_at"))
    freshness = offer.get("freshness_status")
    if (expires is not None and expires <= now) or freshness in ("stale", "expired"):
        return None, True
    effective_status = offer.get("effective_status")
    if effective_status == "available":
        return True, False
    if effective_status == "unavailable":
        return False, False
    if effective_status not in (None, ""):
        return None, False
    status = offer.get("status")
    if status in ("in_stock", "low_stock"):
        return True, False
    if status == "out_of_stock":
        return False, False
    return None, False


def _storefront(offer, product_url):
    host = urlsplit(product_url).hostname
    platforms = PLATFORM_16688 | PLATFORM_SHOP_API
    for key in ("source_store_url", "shop_url", "merchant_url"):
        if parts := _public_url(offer.get(key)):
            storefront = canonical_shop(parts.geturl())
            if storefront:
                return storefront
            if host not in platforms and parts.hostname == host:
                return urlunsplit(parts._replace(fragment="", path=parts.path.rstrip("/")))
    if storefront := canonical_shop(product_url):
        return storefront

    match = re.fullmatch(r"(16688|ldxp|catfk|yunmao)-([A-Za-z0-9]{2,20})", str(offer.get("source_id") or ""), re.I)
    if not match:
        return ""
    platform, code = match[1].lower(), match[2]
    product_path = urlsplit(product_key(product_url)).path
    if platform == "16688" and host in PLATFORM_16688:
        if re.fullmatch(r"S[0-9]{1,19}", code, re.I) and ITEM_16688_PATH.fullmatch(product_path):
            return f"{BASE_16688}/shop/{code.upper()}"
        return ""
    if host not in PLATFORM_SHOP_API or not ITEM_SHOP_API_PATH.fullmatch(product_path):
        return ""
    if (platform == "ldxp" and host in _CATFK_HOSTS) or (platform != "ldxp" and host not in _CATFK_HOSTS):
        return ""

    source_name = str(offer.get("source_name") or "")
    if named_code := re.fullmatch(r"(?:LDXP|链动小铺|链动|CATFK|YUNMAO|云猫(?:寄售)?)\s*/\s*([A-Za-z0-9]{2,20})",
                                  source_name, re.I):
        if named_code[1].casefold() == code.casefold():
            return f"https://{host}/shop/{named_code[1]}"
    # Public platform identifiers may encode lowercase aliases or eight-character shop tokens.
    # The official catfk collector can also encode a name, so require its token shape here.
    if host in _CATFK_HOSTS and (len(code) != 8 or not any(character.isdigit() for character in code)):
        return ""
    if len(code) == 8 and any(character.isdigit() for character in code):
        code = code.upper()
    return f"https://{host}/shop/{code}"


def _shop_seed(offer, product_url):
    source_id = offer.get("source_id")
    name = offer.get("source_store_name") or offer.get("source_name")
    if not isinstance(name, str) or not name.strip():
        return None
    storefront = _storefront(offer, product_url)
    if not storefront:
        return None
    result = {"name": name.strip(), "url": storefront, "product_url": product_url}
    if isinstance(source_id, str) and source_id:
        result["source_id"] = source_id
    return result


def _row(offer, url, context, group, now):
    title = offer.get("title")
    price = offer.get("price")
    currency = offer.get("currency")
    if not isinstance(title, str) or not title.strip() or not isinstance(currency, str):
        return None
    if type(price) not in (float, int) or not math.isfinite(price) or price < 0:
        return None
    seen_at = next((stamp for key in ("verified_at", "last_seen_at", "captured_at")
                    if (stamp := _timestamp(offer.get(key))) is not None), None)
    snapshot_at = _timestamp(group.get("generated_at") or group.get("snapshot_generated_at"))
    stock, stale = _stock(offer, seen_at, snapshot_at, now)
    minimum = offer.get("min_order_quantity")
    if type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum < 1:
        minimum = 1
    available = offer.get("stock_count")
    if stock is True and type(available) in (int, float) and 0 <= available < minimum:
        stock = False
    return {
        "title": title.strip(), "url": url, "detail_url": url, "price": price,
        "stock": stock, "currency": currency.upper(), "context": context,
        "shop": offer.get("source_store_name") or offer.get("source_name") or urlsplit(url).hostname,
        "source_time": seen_at.isoformat() if seen_at else None,
        "source_stale": stale,
        "source_expires_at": offer.get("expires_at"),
        "min_order_quantity": minimum,
    }


def _parse_snapshot(state, now):
    notes = []
    if state.get("error"):
        notes.append(f"PriceAI 读取失败：{state['error']}")
    team = state.get("team")
    rows = {}
    seeds = {}
    groups = _groups(team)
    if not groups:
        notes.append("PriceAI 尚无可用的 Team 公开快照。")
    elif missing := [label for key, label in _PRESETS.items() if key not in groups]:
        notes.append(f"PriceAI 当前快照未公开{'、'.join(missing)}预设。")

    plus_groups = state.get("plus")
    if not isinstance(plus_groups, dict):
        plus_groups = {}
    tracked = groups | {slug: plus_groups[slug] for slug in PLUS_CONTEXTS if isinstance(plus_groups.get(slug), dict)}
    for context, group, offer, url in _ranked_offers(tracked):
        seed = _shop_seed(offer, url)
        is_plus = context in PLUS_CONTEXTS
        if seed and not is_plus:
            seeds.setdefault(seed["url"], seed)
        if context not in _CONTEXT_PRIORITY or not (row := _row(offer, url, context, group, now)):
            continue
        tier = tier_for(row["title"], context)
        if is_plus != (tier == PLUS_TIER):
            continue
        if seed:
            row["shop_url"] = seed["url"]
        if isinstance(offer.get("source_id"), str):
            row["source_id"] = offer["source_id"]
        if state.get("error"):
            row.update(stock=None, source_stale=True)
        key = (url, is_plus)
        old = rows.get(key)
        if old is None or (not row["source_stale"], _CONTEXT_PRIORITY[context]) > (
            not old["source_stale"], _CONTEXT_PRIORITY[old["context"]]
        ):
            rows[key] = row

    team_count = len(seeds)
    for seed in state.get("related") or ():
        if isinstance(seed, dict) and _public_url(seed.get("url")):
            seeds.setdefault(seed["url"], seed)
    extra_count = len(seeds) - team_count

    team_time = groups.get(_TEAM, {}).get("snapshot_generated_at")
    if stamp := _timestamp(team_time or state.get("generated_at")):
        notes.append(f"PriceAI 快照生成于北京时间 {stamp.astimezone(_BEIJING):%Y-%m-%d %H:%M}。")
    if state.get("error"):
        notes.append("PriceAI 沿用上次公开快照，库存待重新核实。")
    elif any(row["source_stale"] for row in rows.values()):
        notes.append("PriceAI 部分报价的库存时效已过或无法确认。")
    notes.append(f"本快照识别 {len(seeds)} 家店铺入口，Team 榜单 {team_count} 家，ChatGPT 相关榜单另发现 {extra_count} 家。")
    return list(rows.values()), list(seeds.values()), notes


def fetch_priceai(fetch, *, cache_path=None):
    """Return (quote rows, merchant seeds, status notes). The fetcher returns URL, type, bytes."""
    path = Path(cache_path).absolute() if cache_path is not None else None
    key = path if path is not None else fetch
    with _LOCK:
        if key not in _STATE:
            _STATE[key] = _load_state(path)
        state = _STATE[key]
        now = datetime.now(timezone.utc)
        last_poll = _timestamp(state.get("last_poll"))
        poll_due = last_poll is None or not timedelta(0) <= now - last_poll < _POLL_INTERVAL
        if poll_due:
            state.update(schema=_SCHEMA, last_poll=now.isoformat())
            try:
                _update_snapshot(fetch, state)
                state.pop("error", None)
            except (OSError, ValueError, RuntimeError) as error:
                state["error"] = str(error).splitlines()[0] if str(error) else type(error).__name__
            _save_state(path, state)
        rows, seeds, notes = _parse_snapshot(state, now)
        if not poll_due:
            for row in rows:
                row["snapshot_reused"] = True
        return rows, seeds, notes
