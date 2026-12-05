"""Offline coverage for discovering merchants beyond the former 24-shop cap."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import price_source


STORE = "https://www.16688.com.cn"
SCHEMA = "price-radar.v1"
POINTER = "https://data.priceai.cc/latest.json"
SNAPSHOT_ID = "discovery-check-25"
SNAPSHOT = f"https://data.priceai.cc/v1/snapshots/{SNAPSHOT_ID}.json"


def shop(number):
    return f"{STORE}/shop/S{number}"


class Fixture:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.stamp = self.now.isoformat()
        self.calls = []
        self.fail_snapshot = False
        self.team = self.group("chatgpt-team-business", (100,))
        self.products = [self.team]
        categories = (
            "chatgpt-plus", "chatgpt-plus-recharge", "chatgpt-go", "chatgpt-pro-5x-account",
            "chatgpt-pro-5x", "chatgpt-codex-service",
        )
        for index, slug in enumerate(categories):
            first = 101 + 5 * index
            self.products.append(self.group(slug, range(first, first + 5)))
        self.products[-1]["presets"] = [
            {"id": "same-shops", "top_offers": [self.offer(100), self.offer(101), self.offer(130)]},
        ]
        self.products.append(self.group("claude-pro", (999,)))

    def offer(self, number):
        return {"url": f"{STORE}/goods/G{number}", "source_id": f"16688-s{number}",
                "source_store_name": f"测试店 {number}", "title": "10x Team 二车",
                "price": 10, "currency": "CNY", "effective_status": "available", "verified_at": self.stamp}

    def group(self, slug, numbers):
        return {"slug": slug, "snapshot_generated_at": self.stamp,
                "top_offers": [self.offer(number) for number in numbers]}

    def fetch(self, url):
        self.calls.append(url)
        data = {"schema_version": SCHEMA, "snapshot_id": SNAPSHOT_ID}
        if url == POINTER:
            data.update(snapshot_url=SNAPSHOT, generated_at=self.stamp)
        elif url == SNAPSHOT:
            if self.fail_snapshot:
                raise OSError("模拟快照暂时不可用")
            data["products"] = self.products
        else:
            raise AssertionError(f"Unexpected URL: {url}")
        return url, "application/json", json.dumps(data).encode("utf-8")

    def legacy_cache(self):
        return {"schema": SCHEMA, "snapshot_id": SNAPSHOT_ID, "discovery_version": 1,
                "last_poll": (self.now - timedelta(minutes=2)).isoformat(), "team": self.team,
                "related": [{"name": f"测试店 {number}", "url": shop(number)} for number in range(101, 125)],
                "related_count": 30}


class ShopDiscoveryTests(unittest.TestCase):
    def test_all_related_shops_are_deduplicated_without_importing_unrelated_quotes(self):
        fixture = Fixture()
        with patch.object(price_source, "_STATE", {}):
            rows, seeds, notes = price_source.fetch_priceai(fixture.fetch)
        self.assertEqual([shop(number) for number in range(100, 131)], [seed["url"] for seed in seeds])
        self.assertEqual([fixture.offer(100)["url"]], [row["url"] for row in rows])
        self.assertTrue(any("ChatGPT 相关榜单另发现 30 家" in note for note in notes))

    def test_plus_snapshot_keeps_distinct_variants_and_rejects_misclassified_listings(self):
        fixture = Fixture()
        shared = fixture.offer(101)
        daily_url = shared["url"] + "?term=1#daily"
        monthly_url = shared["url"] + "?term=30#month"
        trial, recharge = fixture.products[1:3]
        trial["top_offers"] = [
            dict(shared, url=daily_url, title="Plus 日抛成品号", stock_count=1, min_order_quantity=2),
            dict(fixture.offer(102), title="ChatGPT Plus 试用资格号"),
            dict(fixture.offer(103), title="【仅反代无账密】Codex PLUS/Team2X"),
        ]
        recharge["top_offers"] = [dict(shared, url=monthly_url, title="ChatGPT Plus 月卡", price=99)]
        with patch.object(price_source, "_STATE", {}):
            rows, _, _ = price_source.fetch_priceai(fixture.fetch)
        self.assertEqual([POINTER, SNAPSHOT], fixture.calls)
        by_url = {row["url"]: row for row in rows}
        self.assertEqual(set(by_url), {fixture.offer(100)["url"], daily_url, monthly_url})
        self.assertEqual(by_url[daily_url]["context"], "chatgpt-plus")
        self.assertEqual(by_url[daily_url]["min_order_quantity"], 2)
        self.assertIs(by_url[daily_url]["stock"], False)
        self.assertEqual(by_url[monthly_url]["context"], "chatgpt-plus-recharge")
        self.assertEqual(by_url[monthly_url]["price"], 99)
        self.assertIs(by_url[monthly_url]["stock"], True)

    def test_previous_cache_recovers_from_failed_same_snapshot_upgrade(self):
        fixture = Fixture()
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as scratch:
            path = Path(scratch) / "team-cache.json"
            path.write_text(json.dumps(fixture.legacy_cache()), encoding="utf-8")
            fixture.fail_snapshot = True
            with patch.object(price_source, "_STATE", {}):
                rows, seeds, _ = price_source.fetch_priceai(fixture.fetch, cache_path=path)
            self.assertEqual([POINTER, SNAPSHOT], fixture.calls)
            self.assertEqual([shop(number) for number in range(100, 125)], [seed["url"] for seed in seeds])
            self.assertIsNone(rows[0]["stock"])

            cache = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(1, cache["discovery_version"])
            cache["last_poll"] = fixture.legacy_cache()["last_poll"]
            path.write_text(json.dumps(cache), encoding="utf-8")
            fixture.fail_snapshot = False
            fixture.calls.clear()
            with patch.object(price_source, "_STATE", {}):
                rows, seeds, _ = price_source.fetch_priceai(fixture.fetch, cache_path=path)
            self.assertEqual([POINTER, SNAPSHOT], fixture.calls)
            self.assertEqual([shop(number) for number in range(100, 131)], [seed["url"] for seed in seeds])
            self.assertIs(rows[0]["stock"], True)
            cache = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(3, cache["discovery_version"])
            self.assertEqual(set(cache["plus"]), {"chatgpt-plus", "chatgpt-plus-recharge"})
            self.assertNotIn("related_count", cache)


if __name__ == "__main__":
    unittest.main()
