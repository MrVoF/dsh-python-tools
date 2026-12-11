"""Probe local video metadata with ffprobe or read public YouTube metadata with yt-dlp, if installed."""
import json, os, shutil, subprocess
from urllib.parse import urlparse
from pathlib import Path
from _common import ToolError, abs_path, run


def local(req):
    p = abs_path(req.get("path"), "path")
    if not os.path.isfile(p):
        raise ToolError("video file not found: %s" % p)
    probe = req.get("ffprobe_path") or shutil.which("ffprobe")
    if not probe:
        raise ToolError("ffprobe is not installed; install FFmpeg and set ffprobePath, or provide a YouTube URL if yt-dlp is installed")
    cmd = [probe, "-v", "error", "-show_entries", "format=format_name,duration,size,bit_rate:format_tags=title,artist,creation_time:stream=index,codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels,bit_rate", "-of", "json", p]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=min(float(req.get("timeout_sec") or 30), 120))
    except subprocess.TimeoutExpired:
        raise ToolError("ffprobe timed out")
    except FileNotFoundError:
        raise ToolError("ffprobe executable not found: %s" % probe)
    if proc.returncode:
        raise ToolError("ffprobe failed: " + (proc.stderr or "").strip()[-1000:])
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise ToolError("ffprobe returned invalid JSON")
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    return {"ok": True, "source": p, "format": fmt.get("format_name"), "durationSec": float(fmt["duration"]) if fmt.get("duration") else None,
            "sizeBytes": int(fmt["size"]) if fmt.get("size") else os.path.getsize(p), "bitRate": int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
            "tags": fmt.get("tags", {}), "streams": streams}


def youtube(req):
    url = req.get("url")
    if not isinstance(url, str):
        raise ToolError("url must be a YouTube URL")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"):
        raise ToolError("only HTTPS youtube.com and youtu.be URLs are supported")
    exe = req.get("yt_dlp_path") or shutil.which("yt-dlp") or shutil.which("yt_dlp")
    if not exe:
        raise ToolError("yt-dlp is not installed; install it with python -m pip install yt-dlp")
    cmd = [exe, "--dump-single-json", "--skip-download", "--no-warnings", "--no-playlist", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=min(float(req.get("timeout_sec") or 30), 120))
    except subprocess.TimeoutExpired:
        raise ToolError("yt-dlp timed out")
    except FileNotFoundError:
        raise ToolError("yt-dlp executable not found: %s" % exe)
    if proc.returncode:
        raise ToolError("yt-dlp failed: " + (proc.stderr or "").strip()[-1000:])
    try:
        d = json.loads(proc.stdout)
    except ValueError:
        raise ToolError("yt-dlp returned invalid JSON")
    return {"ok": True, "source": "youtube", "id": d.get("id"), "title": d.get("title"), "channel": d.get("channel"),
            "channelId": d.get("channel_id"), "durationSec": d.get("duration"), "viewCount": d.get("view_count"),
            "uploadDate": d.get("upload_date"), "description": (d.get("description") or "")[:4000], "webpageUrl": d.get("webpage_url")}


def main(req):
    if req.get("url"):
        return youtube(req)
    return local(req)


if __name__ == "__main__":
    run({"info": main})
