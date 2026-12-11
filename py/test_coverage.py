"""Run coverage tools and return machine-readable summary where available."""
import json, os, re
from pathlib import Path
from _common import ToolError, abs_path, run
from test_runner import run_command, clip


def main(req):
    cwd = abs_path(req.get("workdir"), "workdir")
    if not Path(cwd).is_dir():
        raise ToolError("workdir not found: %s" % cwd)
    command = (req.get("command") or "").strip()
    if not command:
        p = Path(cwd)
        if (p / "package.json").is_file():
            try:
                if "coverage" in (json.loads((p / "package.json").read_text(encoding="utf-8")).get("scripts") or {}):
                    command = "npm run coverage"
                elif "test:coverage" in (json.loads((p / "package.json").read_text(encoding="utf-8")).get("scripts") or {}):
                    command = "npm run test:coverage"
            except Exception:
                pass
        if not command and ((p / "pyproject.toml").exists() or (p / "pytest.ini").exists() or (p / "tests").is_dir() or any(p.glob("test_*.py")) or any(p.glob("*_test.py"))):
            try:
                import importlib.util
                if importlib.util.find_spec("pytest_cov") is None:
                    raise ToolError("pytest project detected, but pytest-cov is not installed; install it with python -m pip install pytest-cov")
            except ModuleNotFoundError:
                raise ToolError("pytest project detected, but pytest-cov is not installed; install it with python -m pip install pytest-cov")
            command = "python -m pytest --cov --cov-report=json"
        if not command:
            raise ToolError("no coverage command given and none could be detected; pass command or add a coverage script to package.json")
    timeout = float(req.get("timeout_sec") or 600)
    limit = max(100, int(req.get("max_output_chars") or 20000))
    output_path = req.get("coverage_file")
    code, output, duration, timed_out = run_command(command, cwd, timeout)
    report = None
    report_path = None
    candidates = [output_path] if output_path else ["coverage.json", "coverage/coverage-final.json", "coverage.xml", "coverage/coverage.xml"]
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        if not p.is_absolute():
            p = Path(cwd) / p
        if not p.is_file():
            continue
        report_path = str(p.resolve())
        try:
            if p.suffix.lower() == ".json":
                data = json.loads(p.read_text(encoding="utf-8"))
                # coverage.py JSON summary
                if isinstance(data.get("totals"), dict):
                    report = {"format": "coverage.py-json", "summary": data["totals"], "files": len(data.get("files", {}))}
                # Istanbul / nyc coverage-final.json
                elif isinstance(data, dict) and data and all(isinstance(v, dict) for v in data.values()):
                    total = sum(len(v.get("s", {})) for v in data.values())
                    covered = sum(sum(1 for c in v.get("s", {}).values() if c) for v in data.values())
                    report = {"format": "istanbul-json", "files": len(data), "statements": {"total": total, "covered": covered,
                              "pct": round(covered * 100 / total, 2) if total else None}}
            elif p.suffix.lower() == ".xml":
                import xml.etree.ElementTree as ET
                root = ET.parse(p).getroot()
                report = {"format": "cobertura-xml", "lineRate": root.attrib.get("line-rate"), "branchRate": root.attrib.get("branch-rate"),
                          "linesCovered": root.attrib.get("lines-covered"), "linesValid": root.attrib.get("lines-valid"), "branchesCovered": root.attrib.get("branches-covered"),
                          "branchesValid": root.attrib.get("branches-valid"), "packages": len(root.findall(".//package"))}
            if report:
                break
        except Exception as e:
            report = {"parseError": "%s: %s" % (type(e).__name__, e)}
            break
    clipped, was_clipped = clip(output, limit)
    return {"ok": True, "command": command, "workdir": str(Path(cwd).resolve()), "exitCode": code, "passed": code == 0 and not timed_out,
            "timedOut": timed_out, "durationMs": duration, "coverageReportPath": report_path, "coverage": report,
            "output": clipped, "outputClipped": was_clipped}


if __name__ == "__main__":
    run({"run": main})
