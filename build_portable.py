"""Assemble an isolated, portable Windows x64 installation from local CPython."""

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


BUILD_ROOT = Path(__file__).resolve().parent
PYTHON_BINARIES = (
    "python.exe", "python3.dll", "python312.dll",
    "vcruntime140.dll", "vcruntime140_1.dll",
)
PYTHON_EXTENSIONS = (
    "_asyncio.pyd", "_bz2.pyd", "_ctypes.pyd", "_decimal.pyd", "_elementtree.pyd",
    "_hashlib.pyd", "_lzma.pyd", "_msi.pyd", "_multiprocessing.pyd", "_overlapped.pyd",
    "_queue.pyd", "_socket.pyd", "_sqlite3.pyd", "_ssl.pyd", "_tkinter.pyd",
    "_uuid.pyd", "_wmi.pyd", "_zoneinfo.pyd", "libcrypto-3.dll", "libffi-8.dll",
    "libssl-3.dll", "pyexpat.pyd", "select.pyd", "sqlite3.dll", "tcl86t.dll",
    "tk86t.dll", "unicodedata.pyd", "winsound.pyd", "zlib1.dll",
)
EXCLUDE_FROM_LIB = (
    "__pycache__", "*.pyc", "*.pyo", "*.pth", "*.egg-info", "*.dist-info",
    "site-packages", "dist-packages", "sitecustomize.py", "usercustomize.py",
    "ensurepip", "idlelib", "lib2to3", "test", "tests", "turtledemo", "venv",
)


def copy_runtime(prefix, destination):
    destination.mkdir()
    for name in PYTHON_BINARIES:
        shutil.copy2(prefix / name, destination / name)

    dll_source = prefix / "DLLs"
    dll_destination = destination / "DLLs"
    dll_destination.mkdir()
    for name in PYTHON_EXTENSIONS:
        shutil.copy2(dll_source / name, dll_destination / name)

    shutil.copytree(prefix / "Lib", destination / "Lib", ignore=shutil.ignore_patterns(*EXCLUDE_FROM_LIB))
    for folder in ("tcl8", "tcl8.6", "tk8.6"):
        shutil.copytree(
            prefix / "tcl" / folder,
            destination / "tcl" / folder,
            ignore=shutil.ignore_patterns("demos"),
        )
    shutil.copy2(prefix / "LICENSE.txt", destination / "LICENSE-Python.txt")
    for component in ("Tcl", "Tk"):
        shutil.copy2(
            BUILD_ROOT / f"LICENSE-CPython-{component}.txt",
            destination / f"LICENSE-{component}.txt",
        )
    (destination / "python312._pth").write_text("DLLs\nLib\n../app\n", encoding="ascii")


def compile_launcher(destination):
    compiler = (
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    )
    subprocess.run(
        [
            str(compiler), "/nologo", "/target:winexe", "/platform:x64",
            "/optimize+", "/codepage:65001", "/reference:System.Windows.Forms.dll",
            f"/out:{destination / '二车三车价格监控.exe'}", str(BUILD_ROOT / "PortableLauncher.cs"),
        ],
        check=True,
    )


def verify_runtime(package):
    check = """\
import os
import sqlite3
import ssl
import sys
import tkinter
from tkinter import ttk

runtime = os.path.dirname(sys.executable)
package = os.path.dirname(runtime)
for path in sys.path:
    assert os.path.commonpath((package, path)) == package, path
assert sys.flags.isolated and sys.flags.no_site
assert ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED
with sqlite3.connect(':memory:') as db:
    assert db.execute('select 1').fetchone() == (1,)
root = tkinter.Tk()
root.withdraw()
ttk.Treeview(root)
root.update_idletasks()
root.destroy()
print('Isolated Python, TLS, SQLite, Tk and ttk passed')
"""
    subprocess.run(
        [str(package / "runtime" / "python.exe"), "-I", "-B", "-X", "utf8", "-c", check],
        cwd=package,
        check=True,
        timeout=30,
    )


def build(source_directory, filenames, destination):
    if sys.platform != "win32" or platform.machine() != "AMD64" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("Run using the installed x64 Windows CPython 3.12.")
    if destination.exists() or destination.parent != BUILD_ROOT:
        raise RuntimeError("Choose a new destination folder directly under the work directory.")
    if "main.py" not in filenames or any(Path(name).name != name for name in filenames):
        raise RuntimeError("Pass explicit application filenames, including main.py.")
    for name in filenames:
        if not (source_directory / name).is_file():
            raise FileNotFoundError(source_directory / name)

    with tempfile.TemporaryDirectory(prefix="portable-build-", dir=BUILD_ROOT) as temporary:
        staging_root = Path(temporary).resolve()
        if staging_root.parent != BUILD_ROOT:
            raise RuntimeError("The temporary build directory resolved outside the work directory.")
        package = staging_root / "package"
        app = package / "app"
        app.mkdir(parents=True)
        for name in filenames:
            shutil.copy2(source_directory / name, app / name)
        copy_runtime(Path(sys.base_prefix), package / "runtime")
        compile_launcher(package)
        verify_runtime(package)
        package.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=BUILD_ROOT)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("filenames", nargs="+")
    args = parser.parse_args()
    build(args.source_dir.resolve(), args.filenames, args.destination.resolve())
    print(args.destination.resolve())


if __name__ == "__main__":
    main()
