"""Helper for .env files: read (masked by default), write (preserves comments), validate."""
import os
import re

from _common import ToolError, abs_path, run

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
LINE_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_.]*)\s*=(.*)$")
BARE_RE = re.compile(r"^[^\s#\"'$`]*$")


def parse_value(raw):
    raw = raw.strip()
    if raw[:1] == '"':
        m = re.match(r'^"((?:[^"\\]|\\.)*)"', raw)
        if not m:
            return raw[1:]
        table = {"n": "\n", "t": "\t", "r": "\r"}
        return re.sub(r"\\(.)", lambda mm: table.get(mm.group(1), mm.group(1)), m.group(1))
    if raw[:1] == "'":
        m = re.match(r"^'([^']*)'", raw)
        return m.group(1) if m else raw[1:]
    m = re.search(r"\s#", raw)
    if m:
        raw = raw[:m.start()]
    return raw.strip()


def encode(v):
    v = str(v)
    if v == "" or BARE_RE.match(v):
        return v
    if not any(c in v for c in "\n\r'"):
        return "'" + v + "'"
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    bom = raw.startswith(b"\xef\xbb\xbf")
    return raw[3:].decode("utf-8", "replace") if bom else raw.decode("utf-8", "replace"), bom


def parse_file(path):
    text, _ = read_text(path)
    entries = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        m = LINE_RE.match(line)
        if m:
            entries.append({"key": m.group(2), "value": parse_value(m.group(3)), "line": n})
    return entries


def check_keys(keys, label):
    if not isinstance(keys, list):
        raise ToolError("%s must be an array" % label)
    for k in keys:
        if not isinstance(k, str) or not KEY_RE.match(k):
            raise ToolError("invalid variable name in %s: %r" % (label, k))


def read(req):
    path = abs_path(req.get("path"))
    if not os.path.isfile(path):
        raise ToolError("file not found: %s" % path)
    reveal = bool(req.get("reveal"))
    wanted = req.get("keys")
    if wanted is not None:
        check_keys(wanted, "keys")
    entries = parse_file(path)
    seen, dups = {}, []
    for e in entries:
        seen[e["key"]] = seen.get(e["key"], 0) + 1
        if seen[e["key"]] == 2:
            dups.append(e["key"])
    out = []
    for e in entries:
        if wanted and e["key"] not in wanted:
            continue
        v = e["value"]
        item = {"key": e["key"], "line": e["line"], "set": v != "", "length": len(v)}
        item["value"] = v if reveal else ("***" if v else "")
        out.append(item)
    return {"ok": True, "path": path, "revealed": reveal, "count": len(out), "entries": out, "duplicates": dups}


def write(req):
    path = abs_path(req.get("path"))
    sets = req.get("set") or {}
    unset = req.get("unset") or []
    if not isinstance(sets, dict):
        raise ToolError("set must be an object")
    check_keys(list(sets.keys()), "set")
    check_keys(unset, "unset")
    if not sets and not unset:
        raise ToolError("nothing to do: pass set and/or unset")
    both = set(sets) & set(unset)
    if both:
        raise ToolError("keys in both set and unset: %s" % ", ".join(sorted(both)))
    exists = os.path.isfile(path)
    if not exists and not req.get("create"):
        raise ToolError("file not found: %s (pass create=true to create it)" % path)
    text, bom = read_text(path) if exists else ("", False)
    nl = "\r\n" if "\r\n" in text else "\n"
    trailing = text.endswith("\n") or text == ""
    lines = text.splitlines()
    done, added, updated, removed = set(), [], [], []
    out = []
    for line in lines:
        m = None if line.lstrip().startswith("#") else LINE_RE.match(line)
        if m and m.group(2) in sets:
            key = m.group(2)
            out.append(m.group(1) + key + "=" + encode(sets[key]))
            if key not in done:
                updated.append(key)
            done.add(key)
        elif m and m.group(2) in unset:
            if m.group(2) not in removed:
                removed.append(m.group(2))
        else:
            out.append(line)
    for key, val in sets.items():
        if key not in done:
            out.append(key + "=" + encode(val))
            added.append(key)
    body = nl.join(out) + (nl if (trailing or not exists) and out else "")
    data = (b"\xef\xbb\xbf" if bom else b"") + body.encode("utf-8")
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".dsh-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return {"ok": True, "path": path, "created": not exists, "added": added, "updated": updated, "removed": removed,
            "notFoundToRemove": [k for k in unset if k not in removed]}


def validate(req):
    path = abs_path(req.get("path"))
    required = list(req.get("required") or [])
    check_keys(required, "required")
    extra_keys = None
    example = req.get("example")
    if example:
        ex = abs_path(example, "example")
        if not os.path.isfile(ex):
            raise ToolError("example file not found: %s" % ex)
        ex_keys = [e["key"] for e in parse_file(ex)]
        extra_keys = set(ex_keys)
        for k in ex_keys:
            if k not in required:
                required.append(k)
    if not required:
        raise ToolError("nothing to check: pass required and/or example")
    found = os.path.isfile(path)
    entries = parse_file(path) if found else []
    values = {}
    for e in entries:
        values[e["key"]] = e["value"]
    use_proc = bool(req.get("include_process_env"))
    missing, empty, present = [], [], []
    for k in required:
        v = values.get(k)
        src = "file"
        if (v is None or v == "") and use_proc and os.environ.get(k):
            v, src = os.environ.get(k), "process"
        if v is None:
            missing.append(k)
        elif v == "":
            empty.append(k)
        else:
            present.append({"key": k, "source": src})
    out = {"ok": True, "path": path, "fileFound": found, "valid": not missing and not empty,
           "missing": missing, "empty": empty, "present": present}
    if extra_keys is not None:
        out["notInExample"] = [k for k in values if k not in extra_keys]
    return out


if __name__ == "__main__":
    run({"read": read, "write": write, "validate": validate})
