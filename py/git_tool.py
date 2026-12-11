"""Git helper. Read operations plus branch create/switch and commit.
Deliberately absent: push, pull, fetch, reset, rebase, amend, force options, branch delete."""
import os
import re
import subprocess

from _common import ToolError, abs_path, run

US = "\x1f"
RS = "\x1e"
LIST_CAP = 500


def git(req, args, cwd, timeout=60, check=True, read_only=False):
    exe = req.get("git") or "git"
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_PAGER": "cat"})
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    cmd = [exe, "-c", "core.quotepath=false", "-c", "color.ui=never", "-C", cwd] + args
    try:
        p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=timeout)
    except FileNotFoundError:
        raise ToolError("git executable not found (%s); set gitPath in the plugin config" % exe)
    except subprocess.TimeoutExpired:
        raise ToolError("git %s timed out after %ss" % (args[0], timeout))
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise ToolError("git %s failed (exit %d): %s" % (args[0], p.returncode, (err or out).strip()[:1500]))
    return p.returncode, out, err


def repo_root(req):
    cwd = abs_path(req.get("repo"), "repo")
    if not os.path.isdir(cwd):
        raise ToolError("repo directory not found: %s" % cwd)
    _, out, _ = git(req, ["rev-parse", "--show-toplevel"], cwd, read_only=True)
    return cwd, out.strip()


def safe_ref(ref, label="ref"):
    if ref is None or ref == "":
        return None
    if not isinstance(ref, str) or ref.startswith("-") or "\0" in ref or "\n" in ref:
        raise ToolError("invalid %s: %r" % (label, ref))
    return ref


def clean_paths(paths):
    if not paths:
        return []
    if not isinstance(paths, list) or not all(isinstance(p, str) and p and "\0" not in p for p in paths):
        raise ToolError("paths must be a list of non-empty strings")
    return paths


def has_commits(req, cwd):
    code, _, _ = git(req, ["rev-parse", "--verify", "-q", "HEAD"], cwd, check=False, read_only=True)
    return code == 0


def parse_branch_line(line):
    b = line[3:]
    info = {"branch": None, "upstream": None, "ahead": 0, "behind": 0, "detached": False}
    m = re.match(r"^(?:No commits yet on |Initial commit on )(.+)$", b)
    if m:
        info["branch"] = m.group(1)
        info["noCommits"] = True
        return info
    if b.startswith("HEAD (no branch)"):
        info["detached"] = True
        return info
    track = ""
    m = re.match(r"^(.*?) \[(.*)\]$", b)
    if m:
        b, track = m.group(1), m.group(2)
    if "..." in b:
        b, up = b.split("...", 1)
        info["upstream"] = up
    info["branch"] = b
    for part in track.split(", "):
        if part.startswith("ahead "):
            info["ahead"] = int(part[6:])
        elif part.startswith("behind "):
            info["behind"] = int(part[7:])
        elif part == "gone":
            info["upstreamGone"] = True
    return info


CODES = {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied", "T": "typechange", "U": "unmerged"}
CONFLICT = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


def status(req):
    cwd, root = repo_root(req)
    mode = "all" if req.get("untracked_all") else "normal"
    _, out, _ = git(req, ["status", "--porcelain=v1", "-b", "-z", "--untracked-files=" + mode], cwd, read_only=True)
    parts = out.split("\0")
    result = {"ok": True, "root": root}
    result.update(parse_branch_line(parts[0]) if parts and parts[0].startswith("## ") else {})
    staged, unstaged, untracked, conflicted = [], [], [], []
    i = 1
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        xy, path = e[:2], e[3:]
        orig = None
        if "R" in xy or "C" in xy:
            orig = parts[i] if i < len(parts) else None
            i += 1
        if xy == "??":
            untracked.append(path)
        elif xy == "!!":
            continue
        elif xy in CONFLICT:
            conflicted.append(path)
        else:
            item = {"path": path}
            if orig:
                item["from"] = orig
            if xy[0] != " ":
                staged.append(dict(item, status=CODES.get(xy[0], xy[0])))
            if xy[1] != " ":
                unstaged.append(dict(item, status=CODES.get(xy[1], xy[1])))
    result.update({
        "clean": not (staged or unstaged or untracked or conflicted),
        "counts": {"staged": len(staged), "unstaged": len(unstaged), "untracked": len(untracked), "conflicted": len(conflicted)},
        "staged": staged[:LIST_CAP], "unstaged": unstaged[:LIST_CAP],
        "untracked": untracked[:LIST_CAP], "conflicted": conflicted[:LIST_CAP],
    })
    if max(len(staged), len(unstaged), len(untracked), len(conflicted)) > LIST_CAP:
        result["listsTruncatedAt"] = LIST_CAP
    return result


def diff(req):
    cwd, root = repo_root(req)
    ctx = min(max(int(req.get("context_lines") if req.get("context_lines") is not None else 3), 0), 50)
    limit = min(max(int(req.get("max_chars") or 40000), 1000), 400000)
    base = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
    if req.get("staged"):
        base.append("--cached")
    ref = safe_ref(req.get("ref"))
    if ref:
        base.append(ref)
    tail = (["--"] + clean_paths(req.get("paths"))) if req.get("paths") else []
    _, ns, _ = git(req, base + ["--numstat"] + tail, cwd, read_only=True)
    files, added, deleted = [], 0, 0
    for line in ns.splitlines():
        a = line.split("\t", 2)
        if len(a) != 3:
            continue
        binary = a[0] == "-"
        ad, de = (0, 0) if binary else (int(a[0]), int(a[1]))
        added += ad
        deleted += de
        files.append({"path": a[2], "added": ad, "deleted": de, "binary": binary})
    result = {"ok": True, "root": root, "files": files[:LIST_CAP], "fileCount": len(files), "added": added, "deleted": deleted}
    if not req.get("stat_only"):
        _, patch, _ = git(req, base + ["-U%d" % ctx] + tail, cwd, timeout=120, read_only=True)
        result["patchClipped"] = len(patch) > limit
        result["patch"] = patch[:limit]
    return result


def log(req):
    cwd, root = repo_root(req)
    n = min(max(int(req.get("max_count") or 20), 1), 200)
    ref = safe_ref(req.get("ref"))
    if not ref and not has_commits(req, cwd):
        return {"ok": True, "root": root, "commits": [], "note": "repository has no commits yet"}
    fmt = US.join(["%H", "%h", "%an", "%ae", "%aI", "%P", "%s"]) + RS
    args = ["log", "-n", str(n), "--no-color", "--format=" + fmt]
    for key, flag in (("author", "--author="), ("since", "--since="), ("grep", "--grep=")):
        v = req.get(key)
        if v:
            if not isinstance(v, str):
                raise ToolError("%s must be a string" % key)
            args.append(flag + v)
    if req.get("grep"):
        args.append("-i")
    if ref:
        args.append(ref)
    if req.get("paths"):
        args += ["--"] + clean_paths(req.get("paths"))
    _, out, _ = git(req, args, cwd, read_only=True)
    commits = []
    for rec in out.split(RS):
        rec = rec.strip("\n")
        if not rec:
            continue
        f = rec.split(US)
        if len(f) < 7:
            continue
        commits.append({"hash": f[0], "shortHash": f[1], "author": f[2], "email": f[3], "date": f[4],
                        "parents": f[5].split() if f[5] else [], "subject": f[6]})
    return {"ok": True, "root": root, "commits": commits, "count": len(commits)}


def branch(req):
    cwd, root = repo_root(req)
    op = req.get("operation") or "list"
    if op == "list":
        refs = ["refs/heads"] + (["refs/remotes"] if req.get("include_remote") else [])
        fmt = US.join(["%(HEAD)", "%(refname:short)", "%(upstream:short)", "%(objectname:short)", "%(committerdate:iso-strict)", "%(subject)"])
        _, out, _ = git(req, ["for-each-ref", "--format=" + fmt] + refs, cwd, read_only=True)
        rows = []
        for line in out.splitlines():
            f = line.split(US)
            if len(f) < 6:
                continue
            rows.append({"name": f[1], "current": f[0] == "*", "upstream": f[2] or None, "commit": f[3], "date": f[4], "subject": f[5]})
        _, cur, _ = git(req, ["branch", "--show-current"], cwd, read_only=True)
        return {"ok": True, "root": root, "current": cur.strip() or None, "detached": not cur.strip(), "branches": rows}
    name = req.get("name")
    if not isinstance(name, str) or not name or name.startswith("-"):
        raise ToolError("a valid branch name is required")
    code, _, err = git(req, ["check-ref-format", "--branch", name], cwd, check=False, read_only=True)
    if code != 0:
        raise ToolError("invalid branch name: %s" % name)
    if op == "create":
        start = safe_ref(req.get("start_point"), "start_point")
        if req.get("switch"):
            git(req, ["switch", "-c", name] + ([start] if start else []), cwd)
        else:
            git(req, ["branch", name] + ([start] if start else []), cwd)
        _, cur, _ = git(req, ["branch", "--show-current"], cwd, read_only=True)
        return {"ok": True, "created": name, "current": cur.strip() or None}
    if op == "switch":
        git(req, ["switch", name], cwd)
        _, cur, _ = git(req, ["branch", "--show-current"], cwd, read_only=True)
        return {"ok": True, "current": cur.strip() or None}
    raise ToolError("operation must be list, create or switch")


def commit(req):
    cwd, root = repo_root(req)
    msg = req.get("message")
    if not isinstance(msg, str) or not msg.strip():
        raise ToolError("message is required")
    paths = clean_paths(req.get("paths"))
    allflag = bool(req.get("all"))
    if paths and allflag:
        raise ToolError("use either paths or all, not both")
    if paths:
        git(req, ["add", "--"] + paths, cwd)
        args = ["commit", "-m", msg, "--"] + paths
    else:
        args = ["commit", "-m", msg] + (["-a"] if allflag else [])
    code, out, err = git(req, args, cwd, timeout=120, check=False)
    if code != 0:
        raise ToolError("git commit failed (exit %d): %s" % (code, (out + "\n" + err).strip()[:1500]))
    _, head, _ = git(req, ["log", "-1", "--format=%H" + US + "%h" + US + "%s"], cwd, read_only=True)
    h = head.strip().split(US)
    _, names, _ = git(req, ["show", "--name-status", "--format=", "HEAD"], cwd, read_only=True)
    changed = []
    for line in names.splitlines():
        a = line.split("\t")
        if len(a) >= 2:
            changed.append({"status": a[0], "path": a[-1]})
    return {"ok": True, "hash": h[0], "shortHash": h[1], "subject": h[2], "files": changed[:LIST_CAP], "fileCount": len(changed)}


if __name__ == "__main__":
    run({"status": status, "diff": diff, "log": log, "branch": branch, "commit": commit})
