"""Test runner helper for dsh-python-tools. JSON in on stdin, JSON out."""
import json, os, re, subprocess, sys, time
from pathlib import Path


def detect(cwd):
    p = Path(cwd)
    pkg = p / "package.json"
    if pkg.is_file():
        try:
            scripts = (json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {})
            if "test" in scripts:
                return "npm test"
        except (ValueError, OSError):
            pass
    if any((p / f).exists() for f in ("pytest.ini", "tox.ini", "conftest.py")) or (p / "tests").is_dir() or (p / "test").is_dir():
        return "python -m pytest"
    pyproject = p / "pyproject.toml"
    if pyproject.is_file() and "pytest" in pyproject.read_text(encoding="utf-8", errors="ignore"):
        return "python -m pytest"
    if (p / "Cargo.toml").is_file():
        return "cargo test"
    if (p / "go.mod").is_file():
        return "go test ./..."
    return None


def kill_tree(proc):
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for c in parent.children(recursive=True):
            try:
                c.kill()
            except psutil.Error:
                pass
        parent.kill()
        return
    except Exception:
        pass
    if os.name == "nt":
        subprocess.run(["taskkill", "/pid", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


SUMMARY_RE = re.compile(r"(\b\d+\s+(passed|failed|total|skipped|errors?)\b|test result:|\bok\b.*\d+\.\d+s|^(ok|FAIL)\s)", re.I)


def summarize(output):
    for line in reversed(output.splitlines()):
        s = line.strip().strip("=").strip()
        if s and SUMMARY_RE.search(s):
            return s[:300]
    return None


def clip(output, limit):
    if len(output) <= limit:
        return output, False
    head = max(limit // 5, 500)
    tail = limit - head
    return output[:head] + "\n...[%d chars omitted]...\n" % (len(output) - limit) + output[-tail:], True


def base_env():
    return {**os.environ, "CI": "1", "FORCE_COLOR": "0", "NO_COLOR": "1"}


def run_command(command, cwd, timeout):
    t0 = time.time()
    proc = subprocess.Popen(command, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, env=base_env())
    timed_out = False
    try:
        raw, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        try:
            raw, _ = proc.communicate(timeout=10)
        except Exception:
            raw = b""
    output = (raw or b"").decode("utf-8", errors="replace")
    output = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", output)
    return proc.returncode, output, int((time.time() - t0) * 1000), timed_out


def main():
    req = json.load(sys.stdin)
    cwd = req.get("workdir") or req.get("cwd") or os.getcwd()
    if not Path(cwd).is_dir():
        return {"ok": False, "error": "workdir not found: %s" % cwd}
    command = (req.get("command") or "").strip() or detect(cwd)
    if not command:
        return {"ok": False, "error": "no test command given and none could be detected in %s" % cwd}
    timeout = float(req.get("timeout") or 600)
    limit = max(100, int(req.get("max_output_chars") or 20000))
    code, output, duration, timed_out = run_command(command, cwd, timeout)
    clipped, was_clipped = clip(output, limit)
    return {"ok": True, "command": command, "workdir": str(Path(cwd).resolve()), "exitCode": code, "passed": (code == 0 and not timed_out),
            "timedOut": timed_out, "durationMs": duration, "summary": summarize(output),
            "output": clipped, "outputClipped": was_clipped}


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
