# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: custom icons for the mapping list.

Blender draws custom icons from image previews, which it reads from PNG (and
other raster) files. It cannot read SVG, so an SVG is first converted to a
PNG with a tool found on the computer (rsvg-convert, Inkscape or ImageMagick)
in a background thread, and the result is cached on disk.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time

import bpy

from .common import _redraw_ui

_RASTER = {".png", ".jpg", ".jpeg", ".bmp", ".tga", ".tif", ".tiff", ".webp"}
_SVG_PX = 64                       # size the SVG is rendered at
_RECHECK = 2.0                     # seconds between file-change checks

_pcoll = None                      # bpy.utils.previews collection
_cache = {}                        # absolute path -> entry dict
_errors = {}                       # absolute path -> message for the panel
_jobs = set()                      # SVG paths being converted right now
_state = {"redraw": False}         # set by a worker thread, read by the timer


def register_icons():
    global _pcoll
    if _pcoll is None:
        import bpy.utils.previews
        _pcoll = bpy.utils.previews.new()


def unregister_icons():
    global _pcoll
    if _pcoll is not None:
        import bpy.utils.previews
        bpy.utils.previews.remove(_pcoll)
        _pcoll = None
    _cache.clear()
    _errors.clear()


def _abs(path):
    return bpy.path.abspath(path) if path else ""


def _cache_dir():
    try:
        return bpy.utils.extension_path_user(
            __package__, path="icons", create=True)
    except Exception:  # noqa: BLE001
        d = os.path.join(tempfile.gettempdir(), "blendjoy_icons")
        os.makedirs(d, exist_ok=True)
        return d


def _svg_png_path(src, stamp):
    h = hashlib.sha1(("%s|%s|%s" % (src, stamp[0], stamp[1])).encode())
    return os.path.join(_cache_dir(), h.hexdigest()[:20] + ".png")


def _svg_commands(src, out, px):
    """Command lines for the SVG converters that may be installed, best
    first."""
    s = str(px)
    cmds = []
    exe = shutil.which("rsvg-convert")
    if exe:
        cmds.append([exe, "-w", s, "-h", s, "--keep-aspect-ratio",
                     "-o", out, src])
    exe = shutil.which("inkscape")
    if exe:
        cmds.append([exe, src, "--export-type=png", "--export-filename=" + out,
                     "-w", s, "-h", s])
    for name in ("magick", "convert"):
        exe = shutil.which(name)
        if exe:
            cmds.append([exe, "-background", "none", "-density", "300", src,
                         "-resize", "%sx%s" % (s, s), out])
            break
    return cmds


def _convert_svg(src, out, px=_SVG_PX):
    """Render `src` to the PNG `out`. Returns None on success, else a
    message saying why not."""
    cmds = _svg_commands(src, out + ".part.png", px)
    if not cmds:
        return ("SVG needs rsvg-convert, Inkscape or ImageMagick installed "
                "(or use a PNG)")
    part = out + ".part.png"
    for argv in cmds:
        try:
            subprocess.run(argv, capture_output=True, timeout=30, check=False,
                           creationflags=getattr(
                               subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            if os.path.getsize(part) > 0:
                os.replace(part, out)
                return None
        except OSError:
            pass
    try:
        os.remove(part)
    except OSError:
        pass
    return "Could not convert the SVG file"


def _svg_worker(src, out):
    err = _convert_svg(src, out)
    if err:
        _errors[src] = err
    _jobs.discard(src)
    _cache.pop(src, None)            # look again: the PNG exists now
    _state["redraw"] = True


def _load(png, stamp):
    """Load a PNG as a preview and return its icon id (0 if it fails)."""
    name = "%s|%s|%s" % (png, stamp[0], stamp[1])
    p = _pcoll.get(name) if _pcoll is not None else None
    if p is None:
        p = _pcoll.load(name, png, "IMAGE")
    return p.icon_id


def _icon_id(path):
    """The icon id for a mapping's icon file, or 0 to use the default."""
    if not path or _pcoll is None:
        return 0
    src = _abs(path)
    now = time.monotonic()
    ent = _cache.get(src)
    if ent is not None and now - ent["t"] < _RECHECK:
        return ent["id"]
    try:
        st = os.stat(src)
    except OSError:
        _errors[src] = "File not found"
        _cache[src] = {"id": 0, "t": now, "stamp": None}
        return 0
    stamp = (st.st_mtime_ns, st.st_size)
    if ent is not None and ent["stamp"] == stamp:
        ent["t"] = now
        return ent["id"]
    _errors.pop(src, None)
    ext = os.path.splitext(src)[1].lower()
    ident = 0
    try:
        if ext == ".svg":
            png = _svg_png_path(src, stamp)
            if os.path.exists(png):
                ident = _load(png, stamp)
            elif src not in _jobs:
                _jobs.add(src)
                threading.Thread(target=_svg_worker, args=(src, png),
                                 daemon=True).start()
                _cache[src] = {"id": 0, "t": now, "stamp": stamp}
                return 0
            else:
                return 0
        elif ext in _RASTER:
            ident = _load(src, stamp)
        else:
            _errors[src] = "Use a PNG or SVG file"
    except Exception:  # noqa: BLE001
        _errors[src] = "Could not read the image"
        ident = 0
    _cache[src] = {"id": ident, "t": now, "stamp": stamp}
    return ident


def _icon_error(path):
    """A short message for the config panel when the icon can't be used."""
    if not path:
        return ""
    src = _abs(path)
    if src in _jobs:
        return "Converting SVG..."
    return _errors.get(src, "")


def _icon_reset(*_args):
    """The icon setting changed: forget what we know so it is looked at
    again."""
    _cache.clear()
    _errors.clear()


def _icons_poll():
    """Called from the timer: redraw once a background conversion ends."""
    if _state["redraw"]:
        _state["redraw"] = False
        _redraw_ui()
