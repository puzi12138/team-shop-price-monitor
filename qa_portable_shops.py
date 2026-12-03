"""Offline acceptance checks for the portable shop list."""

import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from portable_shops import PortableShops


OLD = "http://16688.store/shop/s101/?track=old"
FIRST = "https://www.16688.com.cn/shop/S101"
SECOND = "https://wzyp.cn/shop/2VWX76A4"


class PortableShopsAcceptance(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "常用店铺.json"
        self.list = PortableShops(self.path)

    def save(self, document, encoding="utf-8"):
        self.path.write_text(json.dumps(document, ensure_ascii=False), encoding=encoding)

    def test_optional_file_does_not_get_created(self):
        self.assertEqual(PortableShops().get(), {})
        self.assertEqual(self.list.get(), {})
        self.assertEqual(self.list.last_error, "")
        self.assertFalse(self.list.toggle(FIRST, False))
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_read_canonical_urls_and_change_only_enabled_entries(self):
        source = {
            "label": "自选监控",
            "shops": [
                {"url": OLD, "name": "甲店", "comment": {"pinned": True}},
                {"url": FIRST, "name": "同店别名", "enabled": True},
                {"url": SECOND, "name": "乙店"},
                {"url": "http://127.0.0.1/shop/S101", "name": "应略过"},
                {"url": "https://www.16688.com.cn/goods/G1001", "name": "应略过"},
                {"url": "https://catfk.com/shop/abc", "enabled": "false"},
            ],
        }
        self.save(source, "utf-8-sig")
        shops = self.list.get()
        self.assertEqual(list(shops), [FIRST, SECOND])
        self.assertEqual(shops[FIRST], {
            "url": FIRST, "name": "甲店", "origin": "常用清单", "enabled": True,
            "seed": {"url": FIRST, "name": "甲店"}, "last_visit": 0,
        })
        self.assertIn("3 条无效", self.list.last_error)
        self.assertTrue(self.list.toggle(OLD, False))
        changed = json.loads(self.path.read_text(encoding="utf-8"))
        source["shops"][0]["enabled"] = False
        source["shops"][1]["enabled"] = False
        self.assertEqual(changed, source)
        self.assertFalse(PortableShops(self.path).get()[FIRST]["enabled"])
        self.assertTrue(PortableShops(self.path).get()[SECOND]["enabled"])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_reload_external_edits_and_keep_progress_only_in_memory(self):
        self.save({"shops": [{"url": OLD, "name": "甲店"}]})
        prior = self.path.read_bytes()
        self.list.update_progress(OLD, 6, 20, 1000)
        first = self.list.get()[FIRST]
        self.assertEqual(first["last_visit"], 1000)
        self.assertEqual(first["seed"]["next_page"], 6)
        self.assertEqual(first["seed"]["next_page_size"], 20)
        self.assertEqual(self.path.read_bytes(), prior)
        self.assertNotIn("next_page", PortableShops(self.path).get()[FIRST]["seed"])

        self.save({"shops": [{"url": FIRST, "name": "改名"}, {"url": SECOND, "name": "乙店"}]})
        changed = self.list.get()
        self.assertEqual(changed[FIRST]["name"], "改名")
        self.assertEqual(changed[FIRST]["seed"]["next_page"], 6)
        self.assertEqual(changed[SECOND]["last_visit"], 0)

        self.assertTrue(self.list.toggle(FIRST, False))
        self.assertTrue(self.list.toggle(FIRST, True))
        self.assertEqual(self.list.get()[FIRST]["last_visit"], 0)
        self.assertNotIn("next_page", self.list.get()[FIRST]["seed"])
        self.save({"shops": [{"url": SECOND, "name": "乙店"}]})
        self.assertNotIn(FIRST, self.list.get())

    def test_failed_write_or_invalid_list_leaves_original_bytes(self):
        self.save({"shops": [{"url": FIRST, "name": "甲店"}]})
        original = self.path.read_bytes()
        with patch("portable_shops.os.replace", side_effect=PermissionError("模拟文件写入阻挡")):
            with self.assertRaises(PermissionError):
                self.list.toggle(FIRST, False)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

        self.path.write_bytes(b"{ broken")
        self.assertEqual(self.list.get(), {})
        self.assertIn("UTF-8", self.list.last_error)
        with self.assertRaises(ValueError):
            self.list.toggle(FIRST, False)
        self.assertEqual(self.path.read_bytes(), b"{ broken")

    def test_an_external_save_during_staging_is_not_overwritten(self):
        self.save({"shops": [{"url": FIRST, "name": "甲店"}]})
        edited = b'{"shops":[{"url":"https://www.16688.com.cn/shop/S101","name":"external"}]}'
        fsync = os.fsync

        def external_save(file_descriptor):
            fsync(file_descriptor)
            self.path.write_bytes(edited)

        with patch("portable_shops.os.fsync", side_effect=external_save):
            with self.assertRaisesRegex(OSError, "其他程序修改"):
                self.list.toggle(FIRST, False)
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_two_open_windows_can_change_different_shops(self):
        self.save({"shops": [{"url": FIRST}, {"url": SECOND}]})
        barrier = Barrier(2)
        fsync = os.fsync

        def slow_flush(file_descriptor):
            time.sleep(.12)
            fsync(file_descriptor)

        def disable(url):
            barrier.wait(timeout=5)
            return PortableShops(self.path).toggle(url, False)

        with patch("portable_shops.os.fsync", side_effect=slow_flush), ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(disable, [FIRST, SECOND])), [True, True])
        self.assertEqual([shop["enabled"] for shop in self.list.get().values()], [False, False])


if __name__ == "__main__":
    unittest.main(verbosity=2)
