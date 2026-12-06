"""Verify that parsing caches preserve product and deadline semantics."""

from datetime import datetime
import unittest

import catalog_rules
import shop_catalog


class ProductCacheTests(unittest.TestCase):
    def test_cached_titles_keep_independent_category_and_deadline_inputs(self):
        title = "独享账号 月卡"
        self.assertEqual(catalog_rules.tier_for(title, "chatgpt-plus"), catalog_rules.PLUS_TIER)
        self.assertIsNone(catalog_rules.tier_for(title, "chatgpt-team"))
        tz = catalog_rules.BEIJING
        listing = "二车 2026-12-06 19:00踢"
        deadline = datetime(2026, 12, 6, 19, tzinfo=tz)
        self.assertEqual(catalog_rules.pricing_window(listing, now=deadline.replace(hour=18)),
                         ("", 1, deadline))
        self.assertEqual(catalog_rules.pricing_window(listing, now=deadline),
                         ("已到期", None, deadline))

    def test_cached_links_preserve_variant_and_canonicalize_aliases(self):
        for variant in ("daily", "weekly", "daily"):
            alias = f"https://16688.store/goods/g1234?utm_source=priceai&sku={variant}"
            expected = f"https://www.16688.com.cn/goods/G1234?sku={variant}"
            self.assertEqual(shop_catalog.product_key(alias), expected)
            self.assertEqual(shop_catalog.product_key(expected), expected)

    def test_long_titles_and_links_are_parsed_without_retaining_cache_entries(self):
        caches = (catalog_rules._normalize_text, catalog_rules._verification_match,
                  catalog_rules._non_plus_match, shop_catalog._product_key)
        before = [cache.cache_info() for cache in caches]
        self.assertTrue(catalog_rules.is_verification_service("用途" * 300 + "仅出售短信验证码"))
        self.assertTrue(catalog_rules.is_non_plus_listing("用途" * 300 + " Pro 附加服务"))
        selector = "a" * 2100
        self.assertEqual(shop_catalog.product_key(f"https://16688.store/goods/g1234?sku={selector}"),
                         f"https://www.16688.com.cn/goods/G1234?sku={selector}")
        self.assertEqual([cache.cache_info() for cache in caches], before)


if __name__ == "__main__":
    unittest.main()
