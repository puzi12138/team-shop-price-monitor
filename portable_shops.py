"""Read and update the optional shop list kept beside a portable installation."""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from public_fetch import public_url
from shop_import import canonical_shop


WRITE_LOCK_SECONDS = 2.0


def _shop_url(value):
    if not isinstance(value, str):
        return ""
    try:
        return canonical_shop(public_url(value.strip()))
    except ValueError:
        return ""


@contextmanager
def _edit_lock(path):
    # Lock a separate file so the list itself can be replaced atomically.
    with path.with_name(f".{path.name}.lock").open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            def lock():
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + WRITE_LOCK_SECONDS
        while True:
            try:
                lock()
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise OSError("常用清单正在被另一个窗口修改，请稍后重试。") from error
                time.sleep(.05)
            else:
                break
        yield


class PortableShops:
    def __init__(self, path=None):
        self.path = Path(path).absolute() if path is not None else None
        self._lock = RLock()
        self._progress = {}
        self.last_error = ""

    def _read(self):
        if self.path is None:
            return None, None
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return None, None
        try:
            document = json.loads(content.decode("utf-8-sig"))
        except (UnicodeError, ValueError) as error:
            raise ValueError("常用店铺.json 无法读取，请保存为 UTF-8 格式的 JSON。") from error
        if not isinstance(document, dict) or not isinstance(document.get("shops"), list):
            raise ValueError("常用店铺.json 需要包含一个 shops 列表。")
        return content, document

    def get(self):
        with self._lock:
            self.last_error = ""
            try:
                _, document = self._read()
            except (OSError, ValueError) as error:
                self.last_error = str(error)
                return {}
            if document is None:
                self._progress.clear()
                return {}

            shops = {}
            skipped = 0
            for entry in document["shops"]:
                url = _shop_url(entry.get("url")) if isinstance(entry, dict) else ""
                enabled = entry.get("enabled", True) if url else None
                if not url or type(enabled) is not bool:
                    skipped += 1
                    continue
                if url in shops:
                    continue
                name = entry.get("name")
                name = (name.strip() if isinstance(name, str) else "") or url.rsplit("/", 1)[1]
                next_page, next_page_size, visit = self._progress.get(url, (None, None, 0))
                seed = {"name": name, "url": url}
                if next_page is not None:
                    seed["next_page"] = next_page
                if next_page_size is not None:
                    seed["next_page_size"] = next_page_size
                shops[url] = dict(url=url, name=name, enabled=enabled, origin="常用清单",
                                  seed=seed, last_visit=visit)
            self._progress = {url: progress for url, progress in self._progress.items() if url in shops}
            if skipped:
                self.last_error = f"常用店铺.json 中有 {skipped} 条无效店铺记录，已略过。"
            return shops

    def _replace(self, original, document):
        staged = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent,
                mode="w", encoding="utf-8", newline="\n", delete=False,
            ) as output:
                staged = Path(output.name)
                json.dump(document, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            if self.path.read_bytes() != original:
                raise OSError("常用清单刚被其他程序修改，请重试。")
            os.replace(staged, self.path)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def toggle(self, url, enabled):
        url = _shop_url(url)
        if self.path is None or not self.path.is_file() or not url:
            return False
        if type(enabled) is not bool:
            raise ValueError("常用店铺启用状态必须为 true 或 false。")
        with self._lock, _edit_lock(self.path):
            original, document = self._read()
            if document is None:
                return False
            entries = [entry for entry in document["shops"] if isinstance(entry, dict)
                       and _shop_url(entry.get("url")) == url]
            if not entries:
                return False
            if any(entry.get("enabled", True) is not enabled for entry in entries):
                for entry in entries:
                    entry["enabled"] = enabled
                self._replace(original, document)
                self._progress.pop(url, None)
            return True

    def update_progress(self, url, next_page, next_page_size, visit):
        url = _shop_url(url)
        if url:
            with self._lock:
                self._progress[url] = (next_page, next_page_size, int(visit))
