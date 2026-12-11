"""Code navigation helper: symbol outline (Python via ast, JS/TS via regex heuristics) and textual reference search."""
import ast
import os
import re
import time

from _common import ToolError, abs_path, run

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build", "out",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "target", ".next", ".nuxt", ".idea", ".vscode", "coverage"}
PY_EXT = {".py", ".pyi"}
JS_EXT = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
DEFAULT_EXT = sorted(PY_EXT | JS_EXT)
SYMBOL_CAP = 1000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FILES = 20000
MAX_SECONDS = 20


def read_source(path):
    with open(path, "rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ToolError("file is larger than %d MB" % (MAX_FILE_BYTES // 1024 // 1024))
    if b"\x00" in raw[:4096]:
        raise ToolError("file looks binary")
    return raw.decode("utf-8-sig", "replace")


def py_sig(a):
    parts = []
    pos = list(a.posonlyargs) + list(a.args)
    first_default = len(pos) - len(a.defaults)
    for i, x in enumerate(pos):
        parts.append(x.arg + ("=..." if i >= first_default else ""))
    if a.vararg:
        parts.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        parts.append("*")
    for x, d in zip(a.kwonlyargs, a.kw_defaults):
        parts.append(x.arg + ("=..." if d is not None else ""))
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    return "(" + ", ".join(parts) + ")"


def py_symbols(src, include_vars):
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        raise ToolError("Python syntax error at line %s: %s" % (e.lineno, e.msg))
    out = []

    def doc(node):
        d = ast.get_docstring(node)
        return d.strip().splitlines()[0][:120] if d else None

    def visit(node, parent, in_class):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                item = {"name": ch.name, "kind": "method" if in_class else "function", "line": ch.lineno,
                        "endLine": getattr(ch, "end_lineno", None), "signature": py_sig(ch.args)}
                if isinstance(ch, ast.AsyncFunctionDef):
                    item["async"] = True
                if parent:
                    item["parent"] = parent
                if ch.decorator_list:
                    item["decorators"] = [ast.unparse(d)[:60] for d in ch.decorator_list][:5]
                d = doc(ch)
                if d:
                    item["doc"] = d
                out.append(item)
                visit(ch, (parent + "." if parent else "") + ch.name, False)
            elif isinstance(ch, ast.ClassDef):
                item = {"name": ch.name, "kind": "class", "line": ch.lineno, "endLine": getattr(ch, "end_lineno", None)}
                if ch.bases:
                    item["bases"] = [ast.unparse(b)[:60] for b in ch.bases][:6]
                if parent:
                    item["parent"] = parent
                d = doc(ch)
                if d:
                    item["doc"] = d
                out.append(item)
                visit(ch, (parent + "." if parent else "") + ch.name, True)
            elif include_vars and not parent and isinstance(ch, (ast.Assign, ast.AnnAssign)):
                targets = ch.targets if isinstance(ch, ast.Assign) else [ch.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        out.append({"name": t.id, "kind": "variable", "line": ch.lineno})
            elif isinstance(ch, (ast.If, ast.Try, ast.With)) and not in_class:
                visit(ch, parent, in_class)

    visit(tree, "", False)
    return out


JS_DECL = [
    ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)")),
    ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
    ("interface", re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?interface\s+([A-Za-z_$][\w$]*)")),
    ("type", re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^=]*>)?\s*=")),
    ("enum", re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")),
]
JS_ARROW = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::\s*[^=]+?)?\s*=>")
JS_FUNEXPR = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b")
JS_VAR = re.compile(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)")
JS_METHOD = re.compile(r"^(\s+)(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*\*?\s*([A-Za-z_$#][\w$]*)\s*(?:<[^>]*>)?\s*\([^;{]*\)\s*(?::\s*[^{;=]+)?\s*\{\s*$")
NOT_METHOD = {"if", "for", "while", "switch", "catch", "function", "return", "else", "with", "do", "try", "finally", "constructor_"}


def js_symbols(src, include_vars):
    out = []
    stack = []  # [indent, member_indent, name]
    for n, line in enumerate(src.splitlines(), 1):
        if not line.strip():
            continue
        ind = len(line) - len(line.lstrip())
        while stack and ind <= stack[-1][0]:
            stack.pop()
        stripped = line.lstrip()
        if stripped.startswith(("//", "*", "/*")):
            continue
        matched = False
        for kind, rx in JS_DECL:
            m = rx.match(line)
            if m:
                item = {"name": m.group(1), "kind": kind, "line": n}
                if stack:
                    item["parent"] = stack[-1][2]
                out.append(item)
                if kind == "class":
                    stack.append([ind, None, m.group(1)])
                matched = True
                break
        if matched:
            continue
        m = JS_ARROW.match(line) or JS_FUNEXPR.match(line)
        if m:
            out.append({"name": m.group(1), "kind": "function", "line": n})
            continue
        if stack:
            m = JS_METHOD.match(line)
            if m and m.group(2) not in NOT_METHOD:
                cls = stack[-1]
                if cls[1] is None:
                    cls[1] = len(m.group(1))
                if len(m.group(1)) == cls[1]:
                    out.append({"name": m.group(2), "kind": "method", "line": n, "parent": cls[2]})
                continue
        if include_vars and ind == 0:
            m = JS_VAR.match(line)
            if m:
                out.append({"name": m.group(1), "kind": "variable", "line": n})
    return out


def symbols(req):
    path = abs_path(req.get("path"))
    if not os.path.isfile(path):
        raise ToolError("file not found: %s" % path)
    ext = os.path.splitext(path)[1].lower()
    src = read_source(path)
    inc = bool(req.get("include_variables"))
    if ext in PY_EXT:
        lang, method, syms = "python", "ast", py_symbols(src, inc)
    elif ext in JS_EXT:
        lang, method, syms = ("typescript" if ext in (".ts", ".tsx", ".mts", ".cts") else "javascript"), "regex-heuristic", js_symbols(src, inc)
    else:
        raise ToolError("unsupported file type %r; supported: %s" % (ext or "(none)", ", ".join(DEFAULT_EXT)))
    total = len(syms)
    syms.sort(key=lambda s: s["line"])
    return {"ok": True, "path": path, "language": lang, "method": method, "lines": src.count("\n") + 1,
            "count": total, "truncated": total > SYMBOL_CAP, "symbols": syms[:SYMBOL_CAP]}


DEF_RX = [
    r"^\s*(?:async\s+)?def\s+{n}\b",
    r"^\s*class\s+{n}\b",
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?function\s*\*?\s*{n}\b",
    r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+{n}\b",
    r"^\s*(?:export\s+)?(?:declare\s+)?interface\s+{n}\b",
    r"^\s*(?:export\s+)?(?:declare\s+)?type\s+{n}\b\s*(?:<[^=]*>)?\s*=",
    r"^\s*(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+{n}\b",
    r"^\s*(?:export\s+)?(?:const|let|var)\s+{n}\b",
]
SYMBOL_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def references(req):
    sym = req.get("symbol")
    if not isinstance(sym, str) or not SYMBOL_RE.match(sym):
        raise ToolError("symbol must be a plain identifier (letters, digits, _ and $)")
    root = abs_path(req.get("root"), "root")
    if not os.path.exists(root):
        raise ToolError("root not found: %s" % root)
    exts = req.get("extensions")
    if exts is None:
        exts = DEFAULT_EXT
    if not isinstance(exts, list) or not all(isinstance(e, str) and e for e in exts):
        raise ToolError("extensions must be an array of strings like [\".py\"]")
    exts = {(e if e.startswith(".") else "." + e).lower() for e in exts}
    cap = min(max(int(req.get("max_results") or 200), 1), 2000)
    flags = re.I if req.get("ignore_case") else 0
    name = re.escape(sym)
    word = re.compile(r"(?<![\w$])" + name + r"(?![\w$])", flags)
    defs = [re.compile(p.format(n=name), flags) for p in DEF_RX]
    base = root if os.path.isdir(root) else os.path.dirname(root)
    files = [root] if os.path.isfile(root) else None
    t0 = time.time()
    scanned = 0
    limit_hit = None
    matches, nd, nr = [], 0, 0
    touched = set()

    def walk():
        if files is not None:
            yield from files
            return
        for d, dirs, names in os.walk(root):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith(".git"))
            for fn in sorted(names):
                yield os.path.join(d, fn)

    for path in walk():
        if os.path.splitext(path)[1].lower() not in exts:
            continue
        if scanned >= MAX_FILES:
            limit_hit = "file limit (%d)" % MAX_FILES
            break
        if time.time() - t0 > MAX_SECONDS:
            limit_hit = "time limit (%ds)" % MAX_SECONDS
            break
        try:
            if os.path.getsize(path) > MAX_FILE_BYTES:
                continue
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        scanned += 1
        for n, line in enumerate(raw.decode("utf-8-sig", "replace").splitlines(), 1):
            if not word.search(line):
                continue
            is_def = any(d.match(line) for d in defs)
            if is_def:
                nd += 1
            else:
                nr += 1
            touched.add(path)
            if len(matches) < cap:
                s = line.strip()
                item = {"file": os.path.relpath(path, base).replace("\\", "/"), "line": n,
                        "kind": "definition" if is_def else "reference", "text": s[:200]}
                if s.startswith(("#", "//", "*", "/*")):
                    item["comment"] = True
                matches.append(item)
    out = {"ok": True, "symbol": sym, "root": root, "filesScanned": scanned,
           "definitions": nd, "references": nr, "filesWithMatches": len(touched),
           "returned": len(matches), "truncated": (nd + nr) > len(matches), "matches": matches,
           "note": "textual match on whole identifiers; it does not resolve scopes, imports or same-named symbols"}
    if limit_hit:
        out["scanStoppedBy"] = limit_hit
    return out


if __name__ == "__main__":
    run({"symbols": symbols, "references": references})
