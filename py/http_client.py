"""HTTP client helper for dsh-python-tools. JSON in on stdin, one JSON object out on stdout."""
import base64, json, ssl, sys, time, urllib.error, urllib.parse, urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def main():
    req = json.load(sys.stdin)
    method = (req.get("method") or "GET").upper()
    url = req["url"]
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return {"ok": False, "error": "only http(s) URLs are supported"}
    if req.get("query"):
        sep = "&" if "?" in url else "?"
        url += sep + urllib.parse.urlencode({k: str(v) for k, v in req["query"].items()}, doseq=True)
    headers = {str(k): str(v) for k, v in (req.get("headers") or {}).items()}
    lower = {k.lower() for k in headers}
    data = None
    if req.get("json_body") is not None:
        data = json.dumps(req["json_body"]).encode("utf-8")
        if "content-type" not in lower:
            headers["Content-Type"] = "application/json"
    elif req.get("body") is not None:
        data = str(req["body"]).encode("utf-8")
    if req.get("bearer_token") and "authorization" not in lower:
        headers["Authorization"] = "Bearer " + req["bearer_token"]
    if "user-agent" not in lower:
        headers["User-Agent"] = "dsh-python-tools/0.1"
    timeout = float(req.get("timeout") or 30)
    max_bytes = int(req.get("maxBytes") or 1048576)
    save_to = req.get("save_to")

    handlers = []
    if req.get("follow_redirects") is False:
        handlers.append(NoRedirect())
    if req.get("verify_ssl") is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, data=data, headers=headers, method=method)

    t0 = time.time()
    try:
        resp = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        resp = e
    except urllib.error.URLError as e:
        return {"ok": False, "error": "network error: %s" % (e.reason,), "elapsedMs": int((time.time() - t0) * 1000)}
    except Exception as e:  # timeouts, bad URLs, ssl
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "elapsedMs": int((time.time() - t0) * 1000)}

    status = getattr(resp, "status", None) or resp.getcode()
    hdrs = {}
    for k, v in resp.headers.items():
        hdrs[k] = hdrs[k] + ", " + v if k in hdrs else v
    result = {
        "ok": True, "method": method, "url": resp.geturl() if hasattr(resp, "geturl") else url,
        "status": status, "reason": getattr(resp, "reason", ""), "success": 200 <= status < 300, "headers": hdrs,
    }
    ctype = resp.headers.get("Content-Type", "") or ""
    charset = resp.headers.get_content_charset() or "utf-8"
    try:
        if save_to:
            total = 0
            with open(save_to, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    total += len(chunk)
            result.update({"savedTo": save_to, "bytes": total})
        else:
            raw = resp.read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            raw = raw[:max_bytes]
            result["bytes"] = len(raw)
            result["truncated"] = truncated
            if b"\x00" in raw[:4096] or ctype.startswith(("image/", "audio/", "video/")) or "octet-stream" in ctype:
                result["binary"] = True
            else:
                body = raw.decode(charset, errors="replace")
                result["body"] = body
                if "json" in ctype and not truncated:
                    try:
                        result["json"] = json.loads(body)
                        del result["body"]
                    except ValueError:
                        pass
    except Exception as e:
        return {"ok": False, "error": "failed reading body: %s: %s" % (type(e).__name__, e), "status": status}
    result["elapsedMs"] = int((time.time() - t0) * 1000)
    return result


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
