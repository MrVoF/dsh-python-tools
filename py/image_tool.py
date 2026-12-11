"""Image helper built on Pillow: info, resize, convert, crop. Animated images: only the first frame is processed."""
import os
import warnings

from _common import ToolError, abs_path, run

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None

EXT_FMT = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".gif": "GIF", ".bmp": "BMP",
           ".tif": "TIFF", ".tiff": "TIFF", ".ico": "ICO"}
MAX_SIDE = 20000


def need_pillow():
    if Image is None:
        raise ToolError("Pillow is not installed. Run: python -m pip install Pillow")


def open_image(path):
    need_pillow()
    p = abs_path(path, "input")
    if not os.path.isfile(p):
        raise ToolError("file not found: %s" % p)
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        img = Image.open(p)
        img.load()
    except Image.DecompressionBombError:
        raise ToolError("image is too large to process safely")
    except Exception as e:
        if type(e).__name__ == "DecompressionBombWarning":
            raise ToolError("image is too large to process safely")
        if type(e).__name__ == "UnidentifiedImageError":
            raise ToolError("not a recognised image file: %s" % p)
        raise
    return p, img


def info(req):
    p, img = open_image(req.get("path"))
    out = {"ok": True, "path": p, "format": img.format, "width": img.width, "height": img.height, "mode": img.mode,
           "fileBytes": os.path.getsize(p), "frames": getattr(img, "n_frames", 1), "animated": bool(getattr(img, "is_animated", False))}
    dpi = img.info.get("dpi")
    if dpi:
        out["dpi"] = [round(float(x), 1) for x in dpi]
    out["hasAlpha"] = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
    exif = {}
    try:
        from PIL.ExifTags import TAGS
        for k, v in img.getexif().items():
            name = TAGS.get(k, str(k))
            if isinstance(v, bytes):
                continue
            if isinstance(v, (int, float, str)):
                exif[name] = v if not isinstance(v, str) else v[:100]
            if len(exif) >= 30:
                break
    except Exception:
        pass
    if exif:
        out["exif"] = exif
    return out


def save(img, out_path, src_path, quality, overwrite):
    ext = os.path.splitext(out_path)[1].lower()
    fmt = EXT_FMT.get(ext)
    if not fmt:
        raise ToolError("unsupported output extension %r; use one of %s" % (ext, ", ".join(sorted(EXT_FMT))))
    same = os.path.normcase(os.path.realpath(out_path)) == os.path.normcase(os.path.realpath(src_path))
    if os.path.exists(out_path) and not overwrite:
        raise ToolError("output exists (set overwrite=true): %s" % out_path)
    if same and not overwrite:
        raise ToolError("output is the input file (set overwrite=true to replace it)")
    if fmt == "JPEG":
        if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            img = bg
        elif img.mode not in ("RGB", "L", "CMYK"):
            img = img.convert("RGB")
    kwargs = {}
    if quality is not None:
        q = int(quality)
        if not 1 <= q <= 100:
            raise ToolError("quality must be between 1 and 100")
        if fmt in ("JPEG", "WEBP"):
            kwargs["quality"] = q
    if fmt == "JPEG":
        kwargs["optimize"] = True
    if fmt == "PNG":
        kwargs["optimize"] = True
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = out_path + ".dsh-tmp"
    try:
        img.save(tmp, format=fmt, **kwargs)
        os.replace(tmp, out_path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return {"output": out_path, "format": fmt, "width": img.width, "height": img.height, "fileBytes": os.path.getsize(out_path)}


def prepare(req, orient=True):
    src, img = open_image(req.get("input"))
    out = abs_path(req.get("output"), "output")
    note = None
    if getattr(img, "is_animated", False):
        note = "animated image: only the first frame was processed"
    if orient:
        img = ImageOps.exif_transpose(img)
    return src, out, img, note


def resize(req):
    src, out, img, note = prepare(req)
    w0, h0 = img.size
    width, height, scale = req.get("width"), req.get("height"), req.get("scale")
    fit = req.get("fit") or "contain"
    if fit not in ("contain", "exact"):
        raise ToolError("fit must be contain or exact")
    if scale is not None:
        if width or height:
            raise ToolError("use scale or width/height, not both")
        s = float(scale)
        if s <= 0:
            raise ToolError("scale must be positive")
        nw, nh = round(w0 * s), round(h0 * s)
    elif width and height:
        width, height = int(width), int(height)
        if fit == "exact":
            nw, nh = width, height
        else:
            r = min(width / w0, height / h0)
            nw, nh = round(w0 * r), round(h0 * r)
    elif width:
        nw = int(width)
        nh = round(h0 * nw / w0)
    elif height:
        nh = int(height)
        nw = round(w0 * nh / h0)
    else:
        raise ToolError("pass width and/or height, or scale")
    nw, nh = max(nw, 1), max(nh, 1)
    if nw > MAX_SIDE or nh > MAX_SIDE:
        raise ToolError("target size %dx%d exceeds the %d px limit" % (nw, nh, MAX_SIDE))
    res = save(img.resize((nw, nh), Image.LANCZOS), out, src, req.get("quality"), bool(req.get("overwrite")))
    res.update({"ok": True, "from": {"width": w0, "height": h0}})
    if note:
        res["note"] = note
    return res


def convert(req):
    src, out, img, note = prepare(req)
    res = save(img, out, src, req.get("quality"), bool(req.get("overwrite")))
    res["ok"] = True
    if note:
        res["note"] = note
    return res


def crop(req):
    src, out, img, note = prepare(req)
    try:
        left, top = int(req.get("left")), int(req.get("top"))
        width, height = int(req.get("width")), int(req.get("height"))
    except (TypeError, ValueError):
        raise ToolError("left, top, width and height are required integers")
    if width <= 0 or height <= 0 or left < 0 or top < 0:
        raise ToolError("left/top must be >= 0 and width/height > 0")
    if left + width > img.width or top + height > img.height:
        raise ToolError("crop box (%d,%d %dx%d) exceeds the image size %dx%d (after EXIF rotation)" % (left, top, width, height, img.width, img.height))
    res = save(img.crop((left, top, left + width, top + height)), out, src, req.get("quality"), bool(req.get("overwrite")))
    res.update({"ok": True, "box": {"left": left, "top": top, "width": width, "height": height}})
    if note:
        res["note"] = note
    return res


if __name__ == "__main__":
    run({"info": info, "resize": resize, "convert": convert, "crop": crop})
