"""System monitoring helper for dsh-python-tools (needs psutil). JSON in, JSON out."""
import json, os, platform, sys, time

try:
    import psutil
except ImportError:
    sys.stdout.write(json.dumps({"ok": False, "error": "psutil is not installed. Run: python -m pip install psutil"}) + "\n")
    sys.exit(0)

GB = 1024 ** 3


def r(x, n=1):
    return round(x, n)


def resources(_):
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    freq = psutil.cpu_freq()
    disks = []
    for p in psutil.disk_partitions(all=False):
        if "cdrom" in p.opts or p.fstype == "":
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        disks.append({"mount": p.mountpoint, "fs": p.fstype, "totalGB": r(u.total / GB), "usedGB": r(u.used / GB), "freeGB": r(u.free / GB), "percent": u.percent})
    net = psutil.net_io_counters()
    return {
        "ok": True,
        "os": "%s %s" % (platform.system(), platform.release()),
        "uptimeHours": r((time.time() - psutil.boot_time()) / 3600),
        "cpu": {"percent": psutil.cpu_percent(interval=0.5), "logical": psutil.cpu_count(), "physical": psutil.cpu_count(logical=False),
                "freqMHz": r(freq.current, 0) if freq else None},
        "memory": {"totalGB": r(vm.total / GB), "usedGB": r(vm.used / GB), "availableGB": r(vm.available / GB), "percent": vm.percent},
        "swap": {"totalGB": r(sw.total / GB), "usedGB": r(sw.used / GB), "percent": sw.percent},
        "disks": disks,
        "network": {"sentMB": r(net.bytes_sent / 1024 ** 2), "recvMB": r(net.bytes_recv / 1024 ** 2)},
    }


def processes(req):
    pattern = (req.get("pattern") or "").lower()
    sort_by = req.get("sort_by") or "cpu"
    limit = int(req.get("limit") or 30)
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    time.sleep(0.4)
    rows = []
    for p in procs:
        try:
            with p.oneshot():
                name = p.name()
                try:
                    cmd = " ".join(p.cmdline())[:200]
                except (psutil.AccessDenied, psutil.ZombieProcess):
                    cmd = ""
                if pattern and pattern not in name.lower() and pattern not in cmd.lower():
                    continue
                rows.append({"pid": p.pid, "name": name, "cpu": r(p.cpu_percent(None)), "memMB": r(p.memory_info().rss / 1024 ** 2),
                             "status": p.status(), "cmd": cmd})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    key = {"cpu": lambda x: -x["cpu"], "memory": lambda x: -x["memMB"], "pid": lambda x: x["pid"], "name": lambda x: x["name"].lower()}.get(sort_by, lambda x: -x["cpu"])
    rows.sort(key=key)
    return {"ok": True, "matched": len(rows), "returned": min(limit, len(rows)), "processes": rows[:limit]}


def info(req):
    try:
        p = psutil.Process(int(req["pid"]))
    except psutil.NoSuchProcess:
        return {"ok": False, "error": "no such process: %s" % req["pid"]}
    out = {"ok": True, "pid": p.pid}
    def grab(key, fn):
        try:
            out[key] = fn()
        except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
            out[key] = None
    grab("name", p.name); grab("status", p.status); grab("user", p.username)
    grab("exe", p.exe); grab("cwd", p.cwd); grab("cmdline", p.cmdline)
    grab("started", lambda: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.create_time())))
    grab("cpuPercent", lambda: p.cpu_percent(0.4))
    grab("memMB", lambda: r(p.memory_info().rss / 1024 ** 2))
    grab("threads", p.num_threads)
    grab("openFiles", lambda: len(p.open_files()))
    grab("parent", lambda: {"pid": p.ppid(), "name": p.parent().name() if p.parent() else None})
    grab("children", lambda: [{"pid": c.pid, "name": c.name()} for c in p.children()][:50])
    grab("listening", lambda: [{"port": c.laddr.port, "ip": c.laddr.ip} for c in p.net_connections(kind="inet") if c.status == "LISTEN"])
    return out


def ports(req):
    want = req.get("port")
    owners = {}
    rows = []
    try:
        conns = psutil.net_connections(kind="inet")
    except psutil.AccessDenied:
        return {"ok": False, "error": "access denied listing connections (run elevated)"}
    for c in conns:
        if not c.laddr:
            continue
        listening = c.status == "LISTEN" or (c.type == 2 and not c.raddr)  # TCP LISTEN or bound UDP
        if not listening or (want and c.laddr.port != int(want)):
            continue
        pid = c.pid
        if pid and pid not in owners:
            try:
                owners[pid] = psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                owners[pid] = None
        rows.append({"port": c.laddr.port, "ip": c.laddr.ip, "proto": "tcp" if c.type == 1 else "udp", "pid": pid, "process": owners.get(pid)})
    rows.sort(key=lambda x: (x["port"], x["proto"]))
    seen, uniq = set(), []
    for x in rows:
        k = (x["port"], x["proto"], x["pid"], x["ip"])
        if k not in seen:
            seen.add(k); uniq.append(x)
    return {"ok": True, "count": len(uniq), "ports": uniq[:300]}


def kill(req):
    pid = int(req["pid"])
    protected = {int(x) for x in (req.get("protectedPids") or [])} | {os.getpid(), os.getppid(), 0, 4}
    try:
        me = psutil.Process(os.getpid())
        protected |= {a.pid for a in me.parents()}
    except psutil.Error:
        pass
    if pid in protected:
        return {"ok": False, "error": "refusing to kill pid %d: it is the harness, one of its ancestors, or a system pid" % pid}
    try:
        p = psutil.Process(pid)
        name = p.name()
    except psutil.NoSuchProcess:
        return {"ok": False, "error": "no such process: %d" % pid}
    victims = [p]
    if req.get("tree"):
        victims = p.children(recursive=True) + [p]
        if any(v.pid in protected for v in victims):
            return {"ok": False, "error": "process tree contains a protected process; aborting"}
    for v in victims:
        try:
            v.kill() if req.get("force") else v.terminate()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            return {"ok": False, "error": "access denied for pid %d" % v.pid}
    gone, alive = psutil.wait_procs(victims, timeout=3)
    if alive and not req.get("force"):
        for v in alive:
            try:
                v.kill()
            except psutil.Error:
                pass
        gone2, alive = psutil.wait_procs(alive, timeout=2)
    return {"ok": not alive, "pid": pid, "name": name, "terminated": len(victims) - len(alive), "stillAlive": [a.pid for a in alive]}


if __name__ == "__main__":
    try:
        req = json.load(sys.stdin)
        fn = {"resources": resources, "processes": processes, "info": info, "ports": ports, "kill": kill}.get(req.get("action"))
        out = fn(req) if fn else {"ok": False, "error": "unknown action"}
    except Exception as e:
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
