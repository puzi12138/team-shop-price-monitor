"""Import merchant links visibly linked from a user-saved comparison page."""
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from shop_catalog import BASE_16688, PLATFORM_16688, PLATFORM_SHOP_API, SHOP_PATH


def canonical_shop(url):
    parts = urlsplit(url)
    match = SHOP_PATH.fullmatch(parts.path)
    if not match or parts.scheme not in ("https", "http") or parts.username or parts.password:
        return ""
    code = match[1]
    if parts.hostname in PLATFORM_16688:
        return BASE_16688 + "/shop/" + (code.upper() if re.fullmatch(r"S\d+", code, re.I) else code)
    if parts.hostname in PLATFORM_SHOP_API:
        return "https://" + parts.hostname + "/shop/" + code
    return ""


class MerchantLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries = {}
        self.link = ""
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            try:
                self.link = canonical_shop(dict(attrs).get("href") or "")
            except ValueError:
                self.link = ""
            self.parts.clear()

    def handle_data(self, data):
        if self.link:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            label = " ".join(" ".join(self.parts).split())
            name = re.split("收录|公开运营|最低价渠道", label, maxsplit=1)[0].strip()
            if name or self.link not in self.entries:
                self.entries[self.link] = name[:90] or self.link.rsplit("/", 1)[1]
            self.link = ""


def saved_merchants(file_path):
    path = Path(file_path)
    with path.open("rb") as source:
        data = source.read(24 * 1024 * 1024 + 1)
    if len(data) > 24 * 1024 * 1024:
        raise ValueError("网页文件超过 24 MB，请分别保存所需商品页")
    parser = MerchantLinks()
    parser.feed(data.decode("utf-8-sig", errors="replace"))
    parser.close()
    if not parser.entries:
        raise ValueError("网页中没有可识别的店铺主页链接。请保存带渠道列表的 PriceAI 网页，或手工添加店铺网址。")
    return parser.entries
