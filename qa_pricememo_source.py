"""Offline checks for PriceMemo's public catalogue and disk cache."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from catalog_rules import tier_for
from pricememo_source import fetch_pricememo


NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
BUSINESS = "chatgpt-business"
PLUS = "chatgpt-plus"


def group(key="one", slug=BUSINESS, **changes):
    offer = dict(original_name="5x Team 二车", price="12.50", currency="cny",
                 source_url=f"https://wzyp.cn/item/{key}", source_platform="ldxp",
                 shop_token="AbC123", shop_name="原店", observed_at="2026-12-13T19:50:00+08:00",
                 stock_state="in_stock", stock_confirmed=True, stock_count=2)
    offer.update(changes)
    return dict(product_slug=slug, representative=offer, lowest_price=1,
                latest_observed_at=NOW.isoformat(), price_currency="USD")


def page(*items, stamp=NOW):
    return dict(items=list(items), snapshot_at=stamp.isoformat())


class PriceMemoSourceTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("pricememo_source.datetime", wraps=datetime))
        self.clock.now.return_value = NOW
        self.pages = {}
        self.queries = []

    def fetch(self, url):
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path),
                         ("https", "ai.pricememo.cn", "/api/v1/catalog/groups"))
        query = dict(parse_qsl(parts.query))
        self.queries.append(query)
        reply = self.pages.get(query.get("q", "Plus"), page())
        if isinstance(reply, Exception):
            raise reply
        return url, "application/json", json.dumps(reply).encode()

    def test_four_bounded_queries_use_representative_title_price_and_time(self):
        self.pages = {"头车": page(group(), group("other", original_name="Team 月卡")),
                      "Plus": page(group("plus", PLUS, original_name="ChatGPT Plus 会员月卡"))}
        rows, seeds, notes = fetch_pricememo(self.fetch)
        filters = dict(limit="50", updated_within_hours="2", in_stock="true")
        self.assertCountEqual(self.queries, [dict(filters, product=BUSINESS, q=q)
                                             for q in ("头车", "二车", "三车")] +
                              [dict(filters, product=PLUS)])
        self.assertCountEqual([tier_for(row["title"], row["context"]) for row in rows], [2, 4])
        for row in rows:
            self.assertEqual((row["price"], row["currency"]), (12.5, "CNY"))
            self.assertEqual(datetime.fromisoformat(row["source_time"]), NOW - timedelta(minutes=10))
        self.assertEqual([seed["url"] for seed in seeds], ["https://wzyp.cn/shop/AbC123"])
        self.assertIn("北京时间 12-13 20:00", " ".join(notes))

    def test_overlap_uses_latest_observation_for_the_same_product_only(self):
        self.pages = {
            "头车": page(group(source_url="https://wzyp.cn/item/one?utm_source=memo",
                             observed_at="2026-12-13T11:50:00Z", price=10)),
            "二车": page(group(observed_at="2026-12-13T11:50:00.010Z", price=12),
                       group(source_url="https://wzyp.cn/item/one?sku=2", price=15)),
            "三车": page(group(observed_at="2026-12-13T11:49:00Z", price=9)),
        }
        rows, _, _ = fetch_pricememo(self.fetch)
        self.assertEqual({r["url"]: r["price"] for r in rows},
                         {"https://wzyp.cn/item/one": 12, "https://wzyp.cn/item/one?sku=2": 15})

    def test_skip_invalid_and_unrelated_rows_and_stale_pages(self):
        invalid = [group(price=price) for price in (0, -1, True, "NaN", "inf", "未知", None)]
        invalid.extend(group(observed_at=t) for t in (None, "bad", "2026-12-13T09:59:59Z",
                                                       "2026-12-13T12:05:01Z"))
        invalid.extend([None, {}, group(original_name="二车 只卖短信验证码"),
                        group(original_name="ChatGPT Plus 月卡"), group(slug="other"),
                        group(source_url="https://127.0.0.1/item/test"), group(source_url=None)])
        self.pages = {"头车": page(*invalid), "二车": page(group(), stamp=NOW - timedelta(hours=3)),
                      "三车": page(group(), stamp=NOW + timedelta(minutes=6)),
                      "Plus": page(group(slug=PLUS))}
        rows, seeds, notes = fetch_pricememo(self.fetch)
        self.assertEqual((rows, seeds), ([], []))
        self.assertIn("二车 快照超出时效", notes)
        self.assertIn("三车 快照超出时效", notes)

    def test_stock_requires_confirmation_and_respects_negative_signals(self):
        self.pages["二车"] = page(group("a", stock_confirmed=False), group("b", stock_count=0),
                                group("c", stock_state="out_of_stock"),
                                group("d", stock_state="low_stock"), group("e"))
        rows, _, _ = fetch_pricememo(self.fetch)
        self.assertEqual({r["url"].split("/")[-1]: r["stock"] for r in rows},
                         dict(a=None, b=False, c=False, d=True, e=True))

    def test_storefront_requires_matching_platform_route_and_valid_token(self):
        self.pages["二车"] = page(
            group(source_platform="yunmao", source_url="https://catfk.com/item/sku",
                  shop_token="catfk:MiXeD"),
            group(source_platform="16688", source_url="https://16688.store/goods/G23",
                  shop_token="16688-S123"),
            group("unknown", source_url="https://shop.example.com/item/other"),
            group("bad", shop_token="../wrong"),
        )
        rows, seeds, _ = fetch_pricememo(self.fetch)
        self.assertEqual(len(rows), 4)
        self.assertCountEqual([s["url"] for s in seeds],
                              ["https://catfk.com/shop/MiXeD", "https://www.16688.com.cn/shop/S123"])
        self.assertEqual([r["source_id"] for r in rows if r["is_16688"]], ["16688-S123"])

    def test_one_failed_query_does_not_discard_others_and_total_failure_is_reported(self):
        self.pages = {"头车": OSError("停机"), "二车": page(group()), "三车": {"items": {}},
                      "Plus": {"items": []}}
        rows, _, notes = fetch_pricememo(self.fetch)
        self.assertEqual(len(rows), 1)
        for label in ("头车", "三车", "Plus"):
            self.assertIn(label + " 读取失败", " ".join(notes))
        self.pages["二车"] = RuntimeError("停机")
        with self.assertRaisesRegex(ValueError, "二车 读取失败"):
            fetch_pricememo(self.fetch)
        with self.assertRaisesRegex(ValueError, "跳转"):
            fetch_pricememo(lambda url: (url + "/other", "", b"{}"))

    def test_disk_cache_rechecks_age_and_expires_after_five_minutes(self):
        cache = Path(self.enterContext(TemporaryDirectory())) / "memo.json"
        self.pages["二车"] = page(group("recent"), group("aging", observed_at="2026-12-13T10:01:00Z"))
        rows, _, _ = fetch_pricememo(self.fetch, cache_path=cache)
        self.assertEqual(len(rows), 2)
        self.clock.now.return_value = NOW + timedelta(minutes=4)
        [row], _, _ = fetch_pricememo(self.fetch, cache_path=cache)
        self.assertTrue(row["snapshot_reused"])
        self.assertEqual(row["url"], "https://wzyp.cn/item/recent")
        self.assertEqual(len(self.queries), 4)
        self.clock.now.return_value = NOW + timedelta(minutes=5)
        self.pages["二车"] = page(group("new"))
        [row], _, _ = fetch_pricememo(self.fetch, cache_path=cache)
        self.assertFalse(row.get("snapshot_reused"))
        self.assertEqual(row["url"], "https://wzyp.cn/item/new")
        self.assertEqual(len(self.queries), 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
