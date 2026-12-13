import math
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache


BEIJING = timezone(timedelta(hours=8))
TIER_LABELS = {1: "头车", 2: "二车", 3: "三车", 4: "Plus"}
PLUS_TIER = 4
PLUS_CONTEXTS = ("chatgpt-plus", "chatgpt-plus-recharge")
_SIMPLIFIED = str.maketrans(
    "車輪兩點時號開發貨後單質結團頭標準員帳賬資試兌換賣無沒過當購買錄啟長終個鐘間訂閱碼僅費課軟驗證簡訊馬",
    "车轮两点时号开发货后单质结团头标准员账账资试兑换卖无没过当购买录启长终个钟间订阅码仅费课软验证简讯马",
)
_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5}
_ORDINAL = r"[0-9一二两三四五]"
_CAR = re.compile(
    rf"(?<![0-9一二两三四五六七八九十])(?:第\s*)?({_ORDINAL})\s*(?:(?:号\s*)?车(?!牌|险)|轮(?!胎|车))"
)
_CAR_NUMBER = re.compile(rf"车次\s*[:=#]?\s*(?:第\s*)?({_ORDINAL})(?![\d.])")
# 头车 is an explicit first-car label. Other car numbers remain excluded so
# a listing for a different product cannot silently enter this monitor.
_HEAD_CAR = re.compile(r"(?<![0-9一二两三四五六七八九十])(?:头车|首车)(?!牌|险)")
_OTHER_CAR = re.compile(r"(?:四车|五车|四轮|五轮)")
_NEGATED_CAR = re.compile(
    rf"(?:不是|并非|不含|不卖|不要|无|非)\s*(?:(?:第\s*)?{_ORDINAL}\s*(?:(?:号\s*)?车|轮)|头车|首车|一车|一轮)"
)
_OTHER_PRODUCT = re.compile(
    r"资格号|试用资格|标准席位|成员账号|母号|子号|兑换码|剪映"
    r"|(?<![a-z0-9])(?:cdk|claude|gemini|capcut|midjourney|grok|cursor|telegram|netflix|k12)(?![a-z0-9])"
)
_CHATGPT = r"(?:chat[\s._-]*gpt|g[\s._-]*p[\s._-]*t|gt[\s._-]*p|open[\s._-]*ai)"
_PLUS = re.compile(rf"(?<![a-z0-9])(?:(?P<chatgpt>{_CHATGPT})[\s._:/-]*)?plus(?![a-z0-9])")
_PLUS_CATEGORY = re.compile(
    rf"{_CHATGPT}[\s._:/-]*plus(?:\s*(?:会员|订阅|试用订阅|正价代充|代充|充值|成品号|账号|账户|月卡))?"
)
_TEAM_CONTEXT = re.compile(
    r"(?<![a-z0-9])(?:team|business|k12)(?![a-z])"
    r"|(?<![\d.])\d+(?:\.\d+)?\s*(?:x|×|倍)\s*(?:team|business)(?![a-z])"
)
_OTHER_GPT_PLAN = re.compile(
    r"(?<![a-z0-9])(?:pro(?![a-z])"
    r"|go(?=\s*(?:会员|订阅|月卡|年卡|成品|代充|充值|直充|埃区|埃及|8\s*刀)))"
)
_PLUS_DELIVERY = re.compile(
    r"会员|订阅|成品|充值|代充|直充|卡充|代开|月卡|季卡|年卡|周卡|日卡|日抛|周抛|账密|卡密|开通|兑换码"
    r"|(?<![a-z0-9])cdk(?![a-z0-9])"
)
_PLUS_OFFER_SIGNAL = re.compile(
    r"成品号|手搓|首登|账密|日抛|周抛|菲区|菲律宾|巴西|接[码马🐴🐎]"
    r"|(?<![a-z0-9])(?:2fa|codex|pix|upi|gopay|ideal)(?![a-z0-9])"
)
_RECEIVE_CODE = r"接[\s.*_\-·\u200b\u200c\u200d\ufeff]*(?:[码马玛吗蚂🐴🐎][\ufe0e\ufe0f]?|m(?![a-z]))"
_SMS = rf"(?:{_RECEIVE_CODE}|验证码)"
_SMS_ONLY = re.compile(
    rf"(?:仅|只)\s*(?:出售|卖|售|提供|发|含)?\s*(?:手机|短信|简讯)?{_SMS}"
    r"(?!\s*(?:后|才|即可|就可|可?(?:登[录入]|使用|认证|验证|激活|绑定)|可用))"
)
_SMS_SERVICE = re.compile(
    rf"(?:单次|[\d一二两三四五六七八九十百]+次)\s*(?:手机)?{_SMS}"
    rf"|(?:全球|全世界|多国|国际)\s*{_RECEIVE_CODE}"
    rf"|(?:单次|一次性|[\d一二两三四五六七八九十百]+次).{{0,32}}{_RECEIVE_CODE}"
    rf"|{_RECEIVE_CODE}.{{0,24}}(?:高成功率|成功率\s*\d|自动换号|分钟重置)"
    rf"|{_SMS}\s*(?:服务|平台|接口|卡密|套餐|次数)"
    r"|(?:短信|简讯)\s*(?:验证码|代收|接收)|代收\s*(?:短信|简讯)"
    r"|手机(?:号码|号)\s*(?:出租|出售|代收|代接)"
    rf"|(?:plus|codex|头车|首车|[一二三123]车)[\s/:|]*(?:用)?{_RECEIVE_CODE}(?=\s*(?:$|[|/，,、【】()]))"
    r"|\b(?:sms|phone)\s+(?:verification\s+)?code\b"
    r"|\b(?:temporary|virtual|disposable)\s+(?:phone\s+)?number\b"
)
_GET_NUMBER = re.compile(r"(?:页面|手动|自助|自主|自动|在线)\s*[取换]\s*号")
_PHONE_VERIFICATION = re.compile(rf"{_SMS}|(?:手机|电话号码|短信|简讯)")
# Product names in a service's "works with" clause describe its audience.
_SERVICE_PURPOSE = re.compile(r"(?:适用于|用于|仅供|面向|\bfor\b|\bworks\s+with\b)[^|,，;；。()【】]+")
_SUBSCRIPTION_DELIVERY = re.compile(
    r"成品|独享(?:账[号户]|号)|账密|账号.{0,12}密码|日抛|周抛|上车后"
    r"|(?:天|日|周|月|年|开通|付费|质保)\s*(?:会员|订阅)"
    r"|正价代充|充值|直充|卡充|月卡|季卡|年卡"
    r"|\b(?:plus\s+accounts?|prepaid\s+subscription|(?:monthly|annual)\s+(?:subscription|membership))\b"
    r"|\bwith\s+(?:account\s+)?credentials\b"
)
_PLUS_UNRELATED = re.compile(
    r"剪映|京东|迅雷|百度网盘|夸克|优酷|芒果|爱奇艺|腾讯视频|饿了么|微软|索尼|酷狗|酷我|网易云|迪士尼"
    r"|(?<![a-z0-9])(?:claude|gemini|capcut|gr[o0]k|cursor|perplexity|telegram|netflix|midjourney|"
    r"spotify|youtube|discord|apple (?:tv|one)|canva|deepseek|disney|playstation|ps\s*plus|"
    r"microsoft|copilot|wps|iphone)(?![a-z0-9])"
)
_PLUS_NOT_DELIVERY = re.compile(
    r"资格号|试用资格|半价资格|普号|白号|反代|无账密|中转|(?:网页|官网|站点)镜像|镜像站"
    r"|补差价|仅供测试|请勿下单|教程"
    rf"|(?:并非|不是|不(?:含|带|送|包含|提供)|无|非)\s*(?:成品(?:账?号)?\s*)?"
    rf"(?:{_CHATGPT}[\s._:/-]*)?plus(?![a-z0-9])"
    r"|(?:半价|试用)\s*(?:优惠)?(?:名额|链接|券|权限)"
    r"|(?<![a-z0-9])plus\s*(?:(?:半价|试用|免费|优惠)\s*)?(?:名额|资格(?!专用))(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:free\s*(?:[新老]号|成品(?:账?号)?|账号|号|会员)|api|sub2\s*/\s*cpa)(?![a-z0-9])"
)
_PAYMENT_CODE = r"(?:cdk(?![a-z0-9])|(?:二维)?码|链接|卡密|工具)"
_PLUS_PAYMENT_ONLY = re.compile(
    rf"(?<!不是)(?<![非不])纯\s*付(?:款)?\s*{_PAYMENT_CODE}"
    rf"|(?:仅|只)\s*(?:提供|出售|卖)?\s*(?:付款|代付)\s*{_PAYMENT_CODE}"
    rf"|{_PAYMENT_CODE}[\s|:-]*(?:仅|只)\s*(?:供|用于)?\s*付款(?!即可)"
)
_MULTIPLIER = re.compile(
    r"(?<![\d.])(?P<amount>\d+(?:\.\d+)?)\s*(?:倍(?:率|额度)?|×|x(?=$|[^a-z0-9]|team|business|gpt))"
)
_TEAM_MULTIPLIER = re.compile(r"\bteam_x(?P<amount>\d+)\b")

_DATE = re.compile(
    r"(?<![\d.:/-])(?:(?P<year>\d{4})\s*[年./-]\s*)?"
    r"(?P<month>1[0-2]|0?[1-9])\s*[月./-]\s*(?P<day>3[01]|[12]\d|0?[1-9])"
    r"(?:\s*[日号])?(?![\d.:%]|\s*[点时倍元折])"
)
_FULL_DATE_TOKEN = re.compile(r"(?<!\d)\d{4}\s*[年./-]\s*\d{1,2}\s*[月./-]\s*\d{1,2}")
_DAY_ONLY = re.compile(r"(?<!\d)(?P<day>\d{1,2})\s*[日号][\s,，:：|｜)\]】]*(?:约|预计)?\s*$")
_LISTING_DATE_WINDOW = 2
_MONTH_DAY_WINDOW = 31
_RELATIVE_DAY = re.compile(r"前天|昨天|昨晚|今天|今日|今晚|当天|明天|明日|明早|明晚|后天")
_DAY_OFFSET = {"前天": -2, "昨天": -1, "昨晚": -1, "明天": 1, "明日": 1, "明早": 1, "明晚": 1, "后天": 2}
_CHINESE_NUMBER = r"[零〇一二两三四五六七八九十]{1,3}"
_CHINESE_DIGITS = {character: digit for digit, character in enumerate("零一二三四五六七八九")}
_CHINESE_DIGITS.update({"〇": 0, "两": 2})
_CLOCK = re.compile(
    r"(?<![\d:.零〇一二两三四五六七八九十])"
    r"(?:(?P<period>凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|夜里|(?<![今明昨])[晚早])\s*)?"
    rf"(?P<hour>2[0-4]|[01]?\d|{_CHINESE_NUMBER})"
    r"(?:\s*(?P<separator>[:.])\s*(?P<minute>[0-5]\d)(?:\s*(?P<point>[点时]))?"
    rf"|\s*(?P<unit>点|时(?!间|候|差|区|长|速))\s*(?:(?P<part>半|一刻|三刻)"
    rf"|(?P<chinese_minutes>{_CHINESE_NUMBER})\s*分(?:钟)?|(?P<minutes>[0-5]?\d)(?:\s*分(?:钟)?)?)?)"
    r"(?![\d.])"
)
_CLOCK_RANGE = re.compile(
    rf"(?<!\d)(?:[01]?\d|2[0-4]|{_CHINESE_NUMBER})\s*(?:[-—–~～至到或])\s*$"
)
_APPROX = r"(?:\s*(?:左右|前后|之前|以前|前|准时|预计|弹性|会|自动|定时))*"
_UPPER_BOUND = re.compile(r"之前|以前|前(?!后)")
_EXPIRY_AFTER = re.compile(
    rf"^(?P<qualifier>{_APPROX})\s*(?:北京时间\s*)?"
    r"(?P<event>踢(?:车|人|出)?|下车|结束|到期|截止|t(?![a-z0-9]))"
)
_EXPIRY_BEFORE = re.compile(
    r"(?:使用至|可用到|可用至|用到|有效至|截止(?:时间|日期)?|到期时间|下车时间|踢(?:车|人)?时间)"
    r"\s*(?:为|是|到|至)?\s*[:：]?\s*$"
)
_OTHER_TIME = re.compile(r"(?:质保|保修|售后|开车|发车|上车|开售|放货|发货)")
_OTHER_TIME_BEFORE = re.compile(
    rf"{_OTHER_TIME.pattern}(?:截止|到期)?(?:时间|日期)?\s*(?:为|是|至|到)?\s*[:：]?\s*$"
)
_OTHER_TIME_AFTER = re.compile(rf"^\s*{_OTHER_TIME.pattern}")
_NO_KICK = re.compile(r"(?:不定时踢|不踢|不会踢|不保(?:被)?踢|不质保(?:被)?踢)")
_DURATION = re.compile(
    r"(?P<start>上车|入车|进车|发车|开车|下单|购买|登录|付款|激活|开通|收货|发货)\s*(?:后|起)\s*"
    r"(?P<usage>(?:仅|只)?\s*(?:可用|使用(?:时间|时长)?))?\s*(?:大约|约)?\s*(?P<minimum>至少|最多|不足)?\s*"
    rf"(?:(?P<amount>\d+(?:\.\d+)?|{_CHINESE_NUMBER})\s*个?\s*(?P<half_before>半)?|(?P<half_only>半))\s*"
    r"(?P<unit>小时|分钟|天|h(?![a-z])|min(?![a-z]))"
    rf"(?:\s*(?:(?P<half_after>半)|(?P<minutes>\d{{1,2}}|{_CHINESE_NUMBER})\s*分(?:钟)?))?"
    r"\s*(?:左右|上下)?\s*(?P<bound>之内|以内|内|之前|以前|前|以上|以下|起)?\s*"
    r"(?:后)?\s*(?:就|自动)?\s*(?P<end>踢(?:车|人|出)?|t(?![a-z])|下车|截止|结束|到期)?"
)
_OTHER_DURATION = re.compile(
    r"(?:(?:质保|保修|售后)(?:期|时长|时间)?|不保(?:证)?|不承诺|并非|不是)\s*[:：]?\s*(?:自|从)?\s*$"
)
_RELATIVE_START = {"入车": "上车", "进车": "上车"}
_START_WITHOUT_CUSTOMER = {"发车", "开车"}
_ENDED = re.compile(r"(?<!质保|保修|售后)(?<!质保期|保修期|售后期)(?:已经|已)\s*(?:到期|结束|下车|踢完|踢车)")
_END_SIGNAL = re.compile(
    r"踢(?!了可补)|下车|(?:可用|使用)(?:至|到)|(?<!质保|保修|售后)(?:到期|截止)(?:时间|日期)"
)
_PARTS = {"半": 30, "一刻": 15, "三刻": 45}
_MINUTES_PER_UNIT = {"小时": 60, "h": 60, "天": 1440, "分钟": 1, "min": 1}


_CACHE_TEXT_LIMIT = 512


def _normalized(value):
    text = str(value or "")
    normalize = _normalize_text if len(text) <= _CACHE_TEXT_LIMIT else _normalize_text.__wrapped__
    return normalize(text)


@lru_cache(maxsize=4096)
def _normalize_text(text):
    return unicodedata.normalize("NFKC", text).translate(_SIMPLIFIED).casefold()


def _verification_service(text):
    match = _verification_match if len(text) <= _CACHE_TEXT_LIMIT else _verification_match.__wrapped__
    return match(text)


@lru_cache(maxsize=4096)
def _verification_match(text):
    if _SMS_ONLY.search(text):
        return True
    service = _SMS_SERVICE.search(text) or (_GET_NUMBER.search(text) and _PHONE_VERIFICATION.search(text))
    return bool(service and not _SUBSCRIPTION_DELIVERY.search(_SERVICE_PURPOSE.sub("", text)))


def is_verification_service(title):
    """Identify a listing for a phone number or verification code."""
    return _verification_service(_normalized(title))


def _non_plus_product(text):
    match = _non_plus_match if len(text) <= _CACHE_TEXT_LIMIT else _non_plus_match.__wrapped__
    return match(text)


@lru_cache(maxsize=4096)
def _non_plus_match(text):
    return bool(_PLUS_NOT_DELIVERY.search(text) or _PLUS_PAYMENT_ONLY.search(text)
                or _PLUS_UNRELATED.search(text) or _OTHER_GPT_PLAN.search(text))


def is_non_plus_listing(title):
    """Identify titles that explicitly describe a different product or service."""
    text = _normalized(title)
    return _verification_service(text) or _non_plus_product(text) or _TEAM_CONTEXT.search(text) is not None


def _plus_offer(text, category):
    if _non_plus_product(text):
        return False
    markers = list(_PLUS.finditer(text))
    explicit = any(match["chatgpt"] for match in markers)
    if explicit:
        return True
    category_is_plus = category in PLUS_CONTEXTS or _PLUS_CATEGORY.fullmatch(category) is not None
    labelled_offer = markers and _PLUS_OFFER_SIGNAL.search(text)
    return bool((category_is_plus or labelled_offer) and _PLUS_DELIVERY.search(text)
                and not _PLUS_UNRELATED.search(category))


def tier_for(title, context=""):
    """Return a ChatGPT Team car tier or a Plus offer with subscription entitlement."""
    text = _normalized(title)
    if _verification_service(text):
        return None
    category = _normalized(context)
    car_markers = _CAR.findall(text) + _CAR_NUMBER.findall(text)
    car_numbers = {_NUMBERS[marker] if marker in _NUMBERS else int(marker) for marker in car_markers}
    if _HEAD_CAR.search(text):
        car_numbers.add(1)
    if _plus_offer(text, category):
        team_label = _TEAM_CONTEXT.search(text)
        if not car_numbers and not _OTHER_CAR.search(text) and not team_label:
            return PLUS_TIER
        # A non-Team product category cannot turn an ambiguous listing into a car.
        if _PLUS.search(text) or not team_label:
            return None
    if car_numbers not in ({1}, {2}, {3}) or _OTHER_CAR.search(text) or _NEGATED_CAR.search(text):
        return None
    if _OTHER_PRODUCT.search(text) or _OTHER_PRODUCT.search(category):
        return None
    amounts = _MULTIPLIER.findall(text)
    if not amounts:
        amounts = _MULTIPLIER.findall(category) + _TEAM_MULTIPLIER.findall(category)
    if any(float(amount) not in (5, 10) for amount in amounts):
        return None
    return next(iter(car_numbers))


def _beijing_datetime(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value.astimezone(BEIJING) if value.tzinfo else value.replace(tzinfo=BEIJING)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=BEIJING)
    return None


def _quantity(value):
    if value is None:
        return 0
    if value in _CHINESE_DIGITS:
        return _CHINESE_DIGITS[value]
    if "十" in value and value.count("十") == 1:
        tens, units = value.split("十")
        if (not tens or tens in _CHINESE_DIGITS) and (not units or units in _CHINESE_DIGITS):
            return _CHINESE_DIGITS.get(tens, 1) * 10 + _CHINESE_DIGITS.get(units, 0)
    try:
        return float(value)
    except ValueError:
        return None


def _relative_hours(match):
    unit_minutes = _MINUTES_PER_UNIT[match["unit"]]
    amount = _quantity(match["amount"])
    extra_minutes = _quantity(match["minutes"])
    halves = sum(bool(match[name]) for name in ("half_only", "half_before", "half_after"))
    if amount is None or extra_minutes is None or halves > 1:
        return None
    if extra_minutes and (unit_minutes != 60 or extra_minutes >= 60 or halves or amount % 1):
        return None
    hours = ((amount + halves / 2) * unit_minutes + extra_minutes) / 60
    if not math.isfinite(hours) or hours <= 0 or match["minimum"] or match["bound"]:
        return None
    return hours


def _split_relative_windows(text):
    intervals = set()
    remaining = []
    start = 0
    for match in _DURATION.finditer(text):
        if not (match["usage"] or match["end"]) or _OTHER_DURATION.search(text[:match.start()]):
            continue
        anchor = _RELATIVE_START.get(match["start"], match["start"])
        hours = None if anchor in _START_WITHOUT_CUSTOMER else _relative_hours(match)
        intervals.add((anchor, hours))
        remaining.append(text[start:match.start()])
        start = match.end()
    remaining.append(text[start:])
    return " | ".join(remaining), intervals


def _calendar_dates(match, years):
    month, day = int(match["month"]), int(match["day"])
    for year in years:
        try:
            yield date(year, month, day)
        except ValueError:
            continue


def _explicit_day(match, reference_day):
    year = match["year"]
    years = [int(year)] if year else range(reference_day.year - 1, reference_day.year + 2)
    return min(_calendar_dates(match, years), key=lambda day: abs(day - reference_day), default=None)


def _month_day(match, listed_day, current_day):
    if listed_day is None:
        return _explicit_day(match, current_day)
    if listed_day > current_day:
        return None
    horizon = min(_MONTH_DAY_WINDOW, (date.max - current_day).days)
    last_day = current_day + timedelta(days=horizon)
    dates = _calendar_dates(match, range(listed_day.year, last_day.year + 1))
    possible = (day for day in dates if listed_day <= day <= last_day)
    day = next(possible, None)
    if day is None or next(possible, None) is not None:
        return None
    return day if abs(day - current_day).days <= _MONTH_DAY_WINDOW else None


def _clock_day(before, date_mentions, day_only, relative_day, listed_day, current_day):
    if date_mentions:
        complete = {_explicit_day(match, current_day) for match in date_mentions if match["year"]}
        if complete:
            if len(complete) != 1 or None in complete:
                return None
            reference_day = complete.pop()
            days = {_explicit_day(match, reference_day) for match in date_mentions}
        else:
            days = {_month_day(match, listed_day, current_day) for match in date_mentions}
        return days.pop() if len(days) == 1 else None
    # Reused older listings do not establish a calendar date for a bare clock.
    nearby_listing = (
        listed_day is not None and 0 <= (current_day - listed_day).days <= _LISTING_DATE_WINDOW
    )
    if not nearby_listing or "过夜" in before[-16:]:
        return None
    relative_date = listed_day + timedelta(days=_DAY_OFFSET.get(relative_day, 0))
    if not day_only:
        return relative_date
    if _DAY_ONLY.search(before[:day_only.start()].rstrip("、或和/ -")):
        return None
    day_number = int(day_only["day"])
    nearby = [
        current_day + timedelta(days=offset)
        for offset in range(-_LISTING_DATE_WINDOW, _LISTING_DATE_WINDOW + 1)
    ]
    day = next((candidate for candidate in nearby if candidate.day == day_number), None)
    return day if not relative_day or day == relative_date else None


def _clock_time(match, relative_day, explicit_date):
    hour = _quantity(match["hour"])
    minute = _PARTS.get(match["part"], 0) or _quantity(match["minute"] or match["minutes"] or match["chinese_minutes"])
    if hour is None or minute is None or hour > 24 or minute > 59 or (hour == 24 and minute):
        return None
    # A bare 11.19 can be a month and day. A separate date or clock marker disambiguates it.
    if match["separator"] == "." and not match["point"] and 1 <= hour <= 12 and 1 <= minute <= 31:
        if not explicit_date:
            return None
    period = match["period"]
    if not period and relative_day in ("今晚", "明晚", "昨晚"):
        period = "晚上"
    if period in ("下午", "傍晚", "晚上", "夜里", "晚") and 1 <= hour <= 12:
        if period in ("晚上", "夜里", "晚") and hour <= 5:
            return None
        if hour < 12 or period in ("晚上", "夜里", "晚"):
            hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    elif period in ("凌晨", "清晨", "早上", "上午", "早") and hour > 12:
        return None
    elif period == "中午" and hour in (1, 2):
        hour += 12
    return timedelta(hours=hour, minutes=minute)


def pricing_window(title, listed_at=None, now=None):
    """Return expiry status, usable hours, and the stated deadline where available."""
    text = _normalized(title)
    if _ENDED.search(text):
        return "已到期", None, None
    remaining, relative_windows = _split_relative_windows(text)
    current = _beijing_datetime(now) or datetime.now(BEIJING)
    listed = _beijing_datetime(listed_at)
    listed_day = listed.date() if listed else None
    deadlines = set()
    upper_bounds = set()
    unexplained_clock = False
    for match in _CLOCK.finditer(remaining):
        before = remaining[:match.start()]
        after = remaining[match.end():]
        if _NO_KICK.match(after.lstrip()):
            continue
        relative = list(_RELATIVE_DAY.finditer(before))
        relative_day = relative[-1][0] if relative else ""
        date_mentions = list(_DATE.finditer(before))
        day_only = _DAY_ONLY.search(before) if not date_mentions else None
        prefix = _RELATIVE_DAY.sub("", _DAY_ONLY.sub("", _DATE.sub("", before))).rstrip(" t")
        expiry_after = _EXPIRY_AFTER.match(after)
        expiry_before = _EXPIRY_BEFORE.search(prefix)
        is_kick = expiry_after and expiry_after["event"].startswith(("踢", "t", "下车"))
        other_time = _OTHER_TIME_BEFORE.search(prefix) or (not expiry_before and _OTHER_TIME_AFTER.match(after))
        if other_time and not is_kick:
            continue
        explicit_date = bool(date_mentions or day_only)
        if not expiry_after and not expiry_before:
            if match["separator"] != "." or match["point"] or explicit_date:
                unexplained_clock = True
            continue
        if _CLOCK_RANGE.search(prefix):
            return "到期待核", None, None
        date_starts = {item.start() for item in date_mentions}
        if any(item.start() not in date_starts for item in _FULL_DATE_TOKEN.finditer(before)):
            return "到期待核", None, None
        if not date_mentions and len({_DAY_OFFSET.get(item[0], 0) for item in relative}) > 1:
            return "到期待核", None, None
        day = _clock_day(before, date_mentions, day_only, relative_day, listed_day, current.date())
        clock = _clock_time(match, relative_day, explicit_date)
        if day is None or clock is None:
            return "到期待核", None, None
        try:
            deadline = datetime.combine(day, time.min, tzinfo=BEIJING) + clock
        except OverflowError:
            return "到期待核", None, None
        qualifier = expiry_after["qualifier"].strip() if expiry_after else ""
        if _UPPER_BOUND.search(qualifier):
            upper_bounds.add(deadline)
        else:
            deadlines.add(deadline)
    if unexplained_clock or len(deadlines) + len(relative_windows) + len(upper_bounds) > 1:
        return "到期待核", None, None
    if deadlines:
        deadline = deadlines.pop()
        if deadline <= current:
            return "已到期", None, deadline
        return "", (deadline - current).total_seconds() / 3600, deadline
    if upper_bounds:
        deadline = upper_bounds.pop()
        if deadline <= current:
            return "已到期", None, deadline
        return "到期待核", None, None
    if _END_SIGNAL.search(_NO_KICK.sub("", remaining)):
        return "到期待核", None, None
    if relative_windows:
        _, hours = relative_windows.pop()
        return "", hours, None
    return "", None, None


def expiry_status(title, source_time=None, now=None):
    """Check a title's stated deadline using a recent original listing date where needed."""
    return pricing_window(title, source_time, now)[0]
