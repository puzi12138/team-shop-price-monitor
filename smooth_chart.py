"""Antialias the price series on Windows without adding a runtime dependency."""

from contextlib import contextmanager
from ctypes import Structure, addressof, byref, c_char_p, c_float, c_int, c_size_t, c_uint32, c_void_p, c_wchar_p
from ctypes import create_string_buffer
from functools import cache
from math import ceil, floor
import atexit
import sys
import tkinter as tk


class _StartupInput(Structure):
    _fields_ = [("version", c_uint32), ("debug", c_void_p),
                ("no_thread", c_int), ("no_codecs", c_int)]


class _GdiPlus:
    def __init__(self):
        from ctypes import WinDLL

        p, n, f, color = c_void_p, c_int, c_float, c_uint32
        self.dll = WinDLL("gdiplus.dll", winmode=0x800)  # System32
        self.functions = {}
        signatures = {
            "GdiplusStartup": (p, p, p), "GdipCreateBitmapFromScan0": (n, n, n, n, p, p),
            "GdipGetImageGraphicsContext": (p, p), "GdipSetSmoothingMode": (p, n),
            "GdipSetPixelOffsetMode": (p, n), "GdipFlush": (p, n), "GdipGraphicsClear": (p, color),
            "GdipCreatePen1": (color, f, n, p), "GdipSetPenLineJoin": (p, n),
            "GdipSetPenStartCap": (p, n), "GdipSetPenEndCap": (p, n), "GdipSetPenDashArray": (p, p, n),
            "GdipCreateSolidFill": (color, p), "GdipDrawLines": (p, p, p, n),
            "GdipDrawPolygon": (p, p, p, n), "GdipFillPolygon": (p, p, p, n, n),
            "GdipDrawEllipse": (p, p, f, f, f, f), "GdipFillEllipse": (p, p, f, f, f, f),
            "GdipDrawRectangle": (p, p, f, f, f, f), "GdipFillRectangle": (p, p, f, f, f, f),
            "GdipDisposeImage": (p,), "GdipDeleteGraphics": (p,),
            "GdipDeletePen": (p,), "GdipDeleteBrush": (p,),
        }
        for name, args in signatures.items():
            function = getattr(self.dll, name)
            function.argtypes = args
            function.restype = c_int
            self.functions[name] = function
        self.token = c_size_t()
        self.call("GdiplusStartup", byref(self.token), byref(_StartupInput(version=1)), None)
        shutdown = self.dll.GdiplusShutdown
        shutdown.argtypes = (c_size_t,)
        shutdown.restype = None
        atexit.register(shutdown, self.token)

    def call(self, function, *arguments):
        status = self.functions[function](*arguments)
        if status:
            raise OSError(f"{function}: GDI+ status {status}")

    @contextmanager
    def resource(self, create, release, *arguments):
        handle = c_void_p()
        self.call(create, *arguments, byref(handle))
        try:
            yield handle
        finally:
            self.functions[release](handle)

    @contextmanager
    def pen(self, color, width, dashes):
        with self.resource("GdipCreatePen1", "GdipDeletePen", color, width, 2) as pen:
            self.call("GdipSetPenLineJoin", pen, 2)  # Round
            self.call("GdipSetPenStartCap", pen, 2)
            self.call("GdipSetPenEndCap", pen, 2)
            if dashes:
                dash = (c_float * len(dashes))(*(float(length) / width for length in dashes))
                self.call("GdipSetPenDashArray", pen, dash, len(dashes))
            yield pen

    def draw(self, graphics, kind, coordinates, fill, outline, width, dashes):
        if kind in ("line", "polygon"):
            points = (c_float * len(coordinates))(*coordinates)
            geometry = (points, len(coordinates) // 2)
            shape = "Lines" if kind == "line" else "Polygon"
        elif kind in ("oval", "rectangle"):
            x, y, right, bottom = coordinates
            geometry = (x, y, right - x, bottom - y)
            shape = "Ellipse" if kind == "oval" else "Rectangle"
        else:
            raise ValueError(f"Unsupported chart item: {kind}")
        if kind != "line" and fill:
            fill_geometry = (*geometry, 0) if kind == "polygon" else geometry
            with self.resource("GdipCreateSolidFill", "GdipDeleteBrush", fill) as brush:
                self.call("GdipFill" + shape, graphics, brush, *fill_geometry)
        stroke = fill if kind == "line" else outline
        if stroke and width:
            with self.pen(stroke, width, dashes) as pen:
                self.call("GdipDraw" + shape, graphics, pen, *geometry)

    def render(self, canvas, items, x, y, width, height):
        stride = width * 4
        pixels = create_string_buffer(stride * height)
        # PixelFormat32bppARGB, one byte per channel in BGRA order.
        with self.resource("GdipCreateBitmapFromScan0", "GdipDisposeImage",
                           width, height, stride, 0x0026200A, pixels) as bitmap:
            with self.resource("GdipGetImageGraphicsContext", "GdipDeleteGraphics", bitmap) as graphics:
                self.call("GdipGraphicsClear", graphics, _argb(canvas.cget("background")))
                self.call("GdipSetSmoothingMode", graphics, 4)  # AntiAlias
                self.call("GdipSetPixelOffsetMode", graphics, 4)  # Half
                for item in items:
                    kind = canvas.type(item)
                    coords = [value - (y if index % 2 else x)
                              for index, value in enumerate(canvas.coords(item))]
                    fill = _argb(canvas.itemcget(item, "fill"))
                    outline = 0 if kind == "line" else _argb(canvas.itemcget(item, "outline"))
                    dashes = canvas.itemcget(item, "dash").split() if kind == "line" else ()
                    self.draw(graphics, kind, coords, fill, outline, float(canvas.itemcget(item, "width")), dashes)
                self.call("GdipFlush", graphics, 1)  # Sync
        return pixels


@cache
def _gdi():
    return _GdiPlus()


def _argb(color):
    if not color:
        return 0
    if len(color) != 7 or not color.startswith("#"):
        raise ValueError("Expected six-digit RGB color.")
    return 0xff000000 | int(color[1:], 16)


class _PhotoBlock(Structure):
    _fields_ = [("pixels", c_void_p), ("width", c_int), ("height", c_int),
                ("stride", c_int), ("pixel_size", c_int), ("offsets", c_int * 4)]


@cache
def _photo_functions():
    from ctypes import PyDLL, WinDLL

    # Use the same Tk 8.6 DLL already loaded by tkinter.
    loaded = WinDLL("kernel32.dll").GetModuleHandleW
    loaded.argtypes, loaded.restype = (c_wchar_p,), c_void_p
    name = "tk86t.dll"
    handle = loaded(name)
    if not handle:
        raise OSError("Tk 8.6 photo library unavailable")
    dll = PyDLL(name, handle=handle)
    find = dll.Tk_FindPhoto
    find.argtypes, find.restype = (c_void_p, c_char_p), c_void_p
    put = dll.Tk_PhotoPutBlock
    put.argtypes, put.restype = (c_void_p, c_void_p, c_void_p, c_int, c_int, c_int, c_int, c_int), c_int
    return find, put


def _photo(canvas, width, height, pixels):
    find, put = _photo_functions()
    image = tk.PhotoImage(master=canvas, width=width, height=height)
    interp = canvas.tk.interpaddr()
    handle = find(interp, image.name.encode("ascii"))
    block = _PhotoBlock(addressof(pixels), width, height, width * 4, 4, (2, 1, 0, 3))
    if not handle or put(interp, handle, byref(block), 0, 0, width, height, 1):
        raise OSError("Could not copy the chart bitmap into Tk")
    return image


def paint_series(canvas, bounds, tags, *, margin=16):
    """Paint chart guides and series under the Canvas labels and return the live image."""
    if sys.platform != "win32" or tk.TkVersion != 8.6:
        return None
    selector = " || ".join(tags)
    left, top, right, bottom = bounds
    left, top = max(0, floor(left) - margin), max(0, floor(top) - margin)
    right = min(canvas.winfo_width(), ceil(right) + margin)
    bottom = min(canvas.winfo_height(), ceil(bottom) + margin)
    width, height = right - left, bottom - top
    if min(width, height) <= 0 or width * height > 3_000_000:
        return None
    items = canvas.find_withtag(selector)
    if not items:
        return None
    try:
        pixels = _gdi().render(canvas, items, left, top, width, height)
        image = _photo(canvas, width, height, pixels)
        picture = canvas.create_image(left, top, anchor="nw", image=image, state="disabled",
                                      tags=("price-series-image",))
        canvas.tag_lower(picture)
        canvas.itemconfigure(selector, state="hidden")
    except (AttributeError, MemoryError, OSError, ValueError, tk.TclError):
        return None
    return image
