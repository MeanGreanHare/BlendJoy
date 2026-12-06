# SPDX-License-Identifier: GPL-3.0-or-later
"""BlendJoy: pictures for the controller view.

The view draws pictures as GPU textures, which Blender makes from loaded
image datablocks. Raster files (PNG with transparency, JPG ...) are loaded
directly. Blender cannot read SVG, so an SVG is first rendered to a large
PNG with a converter found on the computer (rsvg-convert, Inkscape or
ImageMagick) in a background thread, and cached on disk.

Loading writes to bpy.data, so it happens from the timer or from a property
update, never while drawing. Drawing only looks pictures up (`vis_image`).
"""

import hashlib
import os
import tempfile
import threading

import bpy

from .icons import _RASTER, _abs, _convert_svg

VIS_PX = 1024                      # size an SVG is rendered at

_vis = {
    "img": {},          # path as typed -> loaded Image
    "stamp": {},        # path as typed -> (mtime, size) it was loaded at
    "err": {},          # path as typed -> message for the panel
    "jobs": set(),      # SVG files being converted right now
    "dirty": False,     # something changed: redraw the view
    "ready": False,     # a conversion finished: look at the pictures again
    "fix": True,        # load pictures as Non-Color (no darkening)
}


def _set_space(img):
    """Pictures drawn by the gpu module go through a linear to display
    conversion that nothing undoes, so an sRGB picture comes out darker.
    Marking our own copy Non-Color uploads the pixels as they are."""
    try:
        want = "Non-Color" if _vis["fix"] else "sRGB"
        if img.colorspace_settings.name != want:
            img.colorspace_settings.name = want
    except Exception:  # noqa: BLE001
        pass


def vis_apply_colorspace(fix):
    _vis["fix"] = bool(fix)
    for img in list(_vis["img"].values()):
        try:
            _set_space(img)
        except ReferenceError:
            pass
    _vis["dirty"] = True


def vis_dirty():
    """Ask for a redraw of the controller view."""
    _vis["dirty"] = True


def vis_image(path):
    """The loaded picture for `path`, or None. Safe to call while drawing."""
    img = _vis["img"].get(path)
    if img is None:
        return None
    try:
        if img.size[0] <= 0 or img.size[1] <= 0:
            return None
    except (ReferenceError, AttributeError):    # the datablock was removed
        _vis["img"].pop(path, None)
        _vis["stamp"].pop(path, None)
        return None
    return img


def vis_error(path):
    """A message about why `path` has no picture, or ""."""
    if not path:
        return ""
    if _abs(path) in _vis["jobs"]:
        return "Converting SVG..."
    return _vis["err"].get(path, "")


def _cache_dir():
    try:
        return bpy.utils.extension_path_user(
            __package__, path="visual", create=True)
    except Exception:  # noqa: BLE001
        d = os.path.join(tempfile.gettempdir(), "blendjoy_visual")
        os.makedirs(d, exist_ok=True)
        return d


def _stamp(file):
    try:
        st = os.stat(file)
    except OSError:
        return None
    return (int(st.st_mtime), st.st_size)


def _svg_png(src, stamp):
    h = hashlib.sha1(("%s|%s|%s" % (src, stamp[0], stamp[1])).encode())
    return os.path.join(_cache_dir(), h.hexdigest()[:20] + ".png")


def _svg_worker(src, out, path):
    err = _convert_svg(src, out, VIS_PX)
    if err:
        _vis["err"][path] = err
    _vis["jobs"].discard(src)
    _vis["stamp"].pop(path, None)       # look again: the PNG exists now
    _vis["ready"] = True


def _load(path, file, stamp):
    try:
        img = vis_image(path)
        if img is not None:             # the file changed on disk
            img.filepath = file
            img.reload()
        else:                           # our own copy, never a shared one
            img = bpy.data.images.load(file, check_existing=False)
        _set_space(img)
    except Exception as e:  # noqa: BLE001
        _vis["err"][path] = "Could not load the picture: %s" % e
        _vis["img"].pop(path, None)
        return
    _vis["img"][path] = img
    _vis["stamp"][path] = stamp
    _vis["err"].pop(path, None)
    _vis["dirty"] = True


def vis_prepare(path):
    """Make sure the picture at `path` is loaded, converting an SVG first.
    Does nothing when it is already current. Called from the timer and from
    property updates (never from drawing)."""
    if not path:
        return
    src = _abs(path)
    stamp = _stamp(src)
    if stamp is None:
        if path in _vis["img"] or path not in _vis["err"]:
            _vis["dirty"] = True
        _vis["img"].pop(path, None)
        _vis["stamp"].pop(path, None)
        _vis["err"][path] = "File not found"
        return
    if _vis["stamp"].get(path) == stamp and path in _vis["img"]:
        return
    ext = os.path.splitext(src)[1].lower()
    if ext == ".svg":
        out = _svg_png(src, stamp)
        if os.path.exists(out):
            _load(path, out, stamp)
        elif src not in _vis["jobs"]:
            _vis["jobs"].add(src)
            _vis["err"].pop(path, None)
            threading.Thread(target=_svg_worker, args=(src, out, path),
                             daemon=True).start()
        return
    if ext not in _RASTER:
        _vis["err"][path] = "Use a PNG, JPG or SVG file"
        return
    _load(path, src, stamp)


def vis_refresh(paths):
    """Bring every picture in `paths` up to date. Also called after a
    background conversion finishes."""
    _vis["ready"] = False
    for p in set(paths):
        vis_prepare(p)


def _vis_image_update(self, context):
    """Property update for a layer's image path."""
    vis_prepare(getattr(self, "image", None) or getattr(self, "icon", ""))
    _vis["dirty"] = True


def _vis_touch(self, context):
    """Property update for anything the view draws."""
    _vis["dirty"] = True


def _vis_fix_update(self, context):
    vis_apply_colorspace(self.vis_pic_fix)
