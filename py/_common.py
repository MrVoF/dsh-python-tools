"""Shared helpers for dsh-python-tools helper scripts."""
import json
import os
import re
import sys


class ToolError(Exception):
    """Expected failure: the message is shown to the model as-is."""


_URL_CRED = re.compile(r"(://[^:/@\s]+:)[^@\s]+@")


def redact(text):
    """Hide passwords inside URLs such as postgresql://user:secret@host/db."""
    return _URL_CRED.sub(r"\1***@", text)


def abs_path(p, label="path"):
    """Require an absolute path: the host's working directory is not the user's project."""
    if not isinstance(p, str) or not p.strip():
        raise ToolError("%s is required" % label)
    if not os.path.isabs(p):
        raise ToolError("%s must be an absolute path (got %r); the host working directory is not your project" % (label, p))
    return os.path.normpath(p)


def run(handlers):
    try:
        req = json.load(sys.stdin)
        fn = handlers.get(req.get("action"))
        out = fn(req) if fn else {"ok": False, "error": "unknown action"}
    except ToolError as e:
        out = {"ok": False, "error": str(e)}
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, redact(str(e)))}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
