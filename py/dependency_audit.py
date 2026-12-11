"""Run allowlisted dependency audit commands without installing or updating packages."""
import json, os
from pathlib import Path
from _common import ToolError, abs_path, run
from test_runner import run_command, clip

DEFAULTS = {
    "npm": "npm audit --json",
    "pip": "python -m pip_audit --format=json",
    "cargo": "cargo audit --json",
}


def detect(cwd):
    p = Path(cwd)
    if (p / "package-lock.json").exists() or (p / "npm-shrinkwrap.json").exists() or (p / "package.json").exists():
        return "npm"
    if (p / "Cargo.lock").exists() or (p / "Cargo.toml").exists():
        return "cargo"
    if any((p / n).exists() for n in ("requirements.txt", "pyproject.toml", "Pipfile.lock", "poetry.lock")):
        return "pip"
    return None


def audit(req):
    cwd = abs_path(req.get("workdir"), "workdir")
    if not Path(cwd).is_dir():
        raise ToolError("workdir not found: %s" % cwd)
    eco = (req.get("ecosystem") or "auto").lower()
    if eco == "auto":
        eco = detect(cwd)
    if eco not in DEFAULTS:
        raise ToolError("could not infer ecosystem or unsupported value; supported: auto, npm, pip, cargo")
    command = DEFAULTS[eco]
    timeout = float(req.get("timeout_sec") or 300)
    limit = max(100, int(req.get("max_output_chars") or 20000))
    code, output, duration, timed_out = run_command(command, cwd, timeout)
    clipped, was_clipped = clip(output, limit)
    advisories = None
    start = output.find("{")
    if start >= 0:
        try:
            data = json.loads(output[start:])
            if eco == "npm":
                vulns = data.get("metadata", {}).get("vulnerabilities", {})
                advisories = {"total": sum(int(vulns.get(k, 0) or 0) for k in ("info", "low", "moderate", "high", "critical")),
                              "bySeverity": {k: int(vulns.get(k, 0) or 0) for k in ("info", "low", "moderate", "high", "critical")},
                              "dependencies": data.get("metadata", {}).get("dependencies", {}).get("total")}
            elif eco == "pip" and isinstance(data, list):
                advisories = {"total": len(data), "items": [{"name": x.get("name"), "version": x.get("version"),
                               "fixVersions": x.get("fix_versions", []), "ids": [a.get("id") for a in x.get("vulns", [])]} for x in data[:100]]}
            elif eco == "cargo":
                advisories = {"format": "cargo-audit-json", "parsed": True}
        except Exception:
            pass
    return {"ok": True, "ecosystem": eco, "command": command, "workdir": str(Path(cwd).resolve()), "exitCode": code,
            "passed": code == 0 and not timed_out, "timedOut": timed_out, "durationMs": duration,
            "advisories": advisories, "output": clipped, "outputClipped": was_clipped}


if __name__ == "__main__":
    run({"audit": audit})
