"""Archive helper for dsh-python-tools (zip / tar*). JSON in on stdin, JSON out."""
import json, os, sys, tarfile, zipfile
from pathlib import Path

MAX_TOTAL = 8 * 1024 ** 3  # refuse to extract more than 8 GiB (zip-bomb guard)
TAR_MODES = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}


def infer_format(p):
    n = p.lower()
    for suffix, fmt in ((".tar.gz", "tar.gz"), (".tgz", "tar.gz"), (".tar.bz2", "tar.bz2"), (".tbz2", "tar.bz2"),
                        (".tar.xz", "tar.xz"), (".txz", "tar.xz"), (".tar", "tar"), (".zip", "zip")):
        if n.endswith(suffix):
            return fmt
    return None


def iter_sources(sources, out_abs):
    for s in sources:
        p = Path(s)
        if not p.exists():
            raise FileNotFoundError("source not found: %s" % s)
        base = p.resolve().name or p.name
        if p.is_dir():
            yield p, base
            for root, dirs, files in os.walk(p):
                for name in dirs + files:
                    full = Path(root) / name
                    if full.resolve() == out_abs:
                        continue
                    yield full, str(Path(base) / full.relative_to(p)).replace("\\", "/")
        else:
            if p.resolve() != out_abs:
                yield p, base


def create(req):
    out = Path(req["output"])
    fmt = req.get("format") or infer_format(str(out))
    if fmt not in ("zip", "tar", "tar.gz", "tar.bz2", "tar.xz"):
        return {"ok": False, "error": "cannot determine format; pass format or use a known extension"}
    if out.exists() and not req.get("overwrite"):
        return {"ok": False, "error": "output exists (set overwrite=true): %s" % out}
    out.parent.mkdir(parents=True, exist_ok=True)
    out_abs = out.resolve()
    count = 0
    try:
        if fmt == "zip":
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
                for full, arc in iter_sources(req["sources"], out_abs):
                    zf.write(full, arc)
                    count += 1
        else:
            with tarfile.open(out, TAR_MODES[fmt]) as tf:
                for full, arc in iter_sources(req["sources"], out_abs):
                    tf.add(full, arcname=arc, recursive=False)
                    count += 1
    except Exception:
        try:
            out.unlink()
        except OSError:
            pass
        raise
    return {"ok": True, "output": str(out_abs), "format": fmt, "entries": count, "sizeBytes": out.stat().st_size}


def inside(dest, target):
    try:
        target.relative_to(dest)
        return True
    except ValueError:
        return False


def extract(req):
    arc = Path(req["archive"])
    dest = Path(req["destination"])
    if not arc.is_file():
        return {"ok": False, "error": "archive not found: %s" % arc}
    dest.mkdir(parents=True, exist_ok=True)
    dest_abs = dest.resolve()
    overwrite = bool(req.get("overwrite"))
    n = 0
    if zipfile.is_zipfile(arc):
        with zipfile.ZipFile(arc) as zf:
            total = sum(i.file_size for i in zf.infolist())
            if total > MAX_TOTAL:
                return {"ok": False, "error": "archive expands to %d bytes (> limit)" % total}
            for info in zf.infolist():
                target = (dest_abs / info.filename).resolve()
                if not inside(dest_abs, target):
                    return {"ok": False, "error": "blocked unsafe path in archive: %s" % info.filename}
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if target.exists() and not overwrite:
                    return {"ok": False, "error": "would overwrite %s (set overwrite=true)" % target, "extractedSoFar": n}
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        dst.write(chunk)
                n += 1
        return {"ok": True, "format": "zip", "destination": str(dest_abs), "filesExtracted": n}
    if tarfile.is_tarfile(arc):
        with tarfile.open(arc, "r:*") as tf:
            members = tf.getmembers()
            total = sum(m.size for m in members if m.isfile())
            if total > MAX_TOTAL:
                return {"ok": False, "error": "archive expands to %d bytes (> limit)" % total}
            for m in members:
                target = (dest_abs / m.name).resolve()
                if not inside(dest_abs, target):
                    return {"ok": False, "error": "blocked unsafe path in archive: %s" % m.name}
                if m.isfile() and target.exists() and not overwrite:
                    return {"ok": False, "error": "would overwrite %s (set overwrite=true)" % target, "extractedSoFar": n}
            tf.extractall(dest_abs, filter="data")
            n = sum(1 for m in members if m.isfile())
        return {"ok": True, "format": "tar", "destination": str(dest_abs), "filesExtracted": n}
    return {"ok": False, "error": "not a recognised zip/tar archive: %s" % arc}


def listing(req):
    arc = Path(req["archive"])
    limit = int(req.get("limit") or 500)
    if not arc.is_file():
        return {"ok": False, "error": "archive not found: %s" % arc}
    entries, total_files, total_size = [], 0, 0
    if zipfile.is_zipfile(arc):
        fmt = "zip"
        with zipfile.ZipFile(arc) as zf:
            for i in zf.infolist():
                total_files += 0 if i.is_dir() else 1
                total_size += i.file_size
                if len(entries) < limit:
                    entries.append({"name": i.filename, "size": i.file_size, "compressed": i.compress_size, "dir": i.is_dir()})
    elif tarfile.is_tarfile(arc):
        fmt = "tar"
        with tarfile.open(arc, "r:*") as tf:
            for m in tf:
                total_files += 1 if m.isfile() else 0
                total_size += m.size if m.isfile() else 0
                if len(entries) < limit:
                    entries.append({"name": m.name, "size": m.size, "dir": m.isdir()})
    else:
        return {"ok": False, "error": "not a recognised zip/tar archive: %s" % arc}
    return {"ok": True, "format": fmt, "files": total_files, "totalSizeBytes": total_size,
            "entries": entries, "truncated": (total_files > 0 and len(entries) >= limit)}


if __name__ == "__main__":
    try:
        req = json.load(sys.stdin)
        fn = {"create": create, "extract": extract, "list": listing}.get(req.get("action"))
        out = fn(req) if fn else {"ok": False, "error": "unknown action"}
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
