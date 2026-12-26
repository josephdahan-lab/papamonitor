#!/usr/bin/env python3
import collections
import http.server
import json
import subprocess
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import uptimes
from papa_auth import PapaAuth, PapaHandler

VERSION = "3.1"
PORT = int(os.environ.get("PORT", 8088))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MONITOR_LOG = os.path.join(SCRIPT_DIR, "monitor.log")
BOOTS_LOG = os.path.join(SCRIPT_DIR, "boots.log")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "monitor.conf")
OUTSIDE_FILE = os.path.join(SCRIPT_DIR, "state", "outside.json")

# Whitelist of config keys editable from the web UI. Each entry is
# (key, type, label, help). The type controls parsing and rendering.
EDITABLE_CONFIG = [
    ("EMAIL_ENABLED",     "bool", "Email alerts",     "Send email when a threshold is crossed."),
    ("EMAIL_TO",          "str",  "Email recipient",  "Address that receives the alerts."),
    ("EMAIL_COOLDOWN",    "int",  "Email cooldown (s)", "Seconds between repeated alerts for the same issue."),
    ("TEMP_WARN",         "int",  "Temp warn (°C)",   "Warning threshold for CPU temperature."),
    ("TEMP_CRIT",         "int",  "Temp critical (°C)", "Critical threshold for CPU temperature."),
    ("MEM_WARN",          "int",  "Memory warn (%)",  "Warn when memory usage exceeds this percentage."),
    ("DISK_WARN",         "int",  "Disk warn (%)",    "Warn when root disk usage exceeds this percentage."),
    ("DISK_CRIT",         "int",  "Disk critical (%)", "Critical disk usage threshold."),
    ("CPU_LOAD_WARN",     "float", "CPU load warn",   "Warn when 1-min load > cores × this multiplier."),
    ("WIFI_WARN",         "int",  "WiFi warn (dBm)",  "Warn when signal weaker than this (more negative)."),
    ("WIFI_WATCHDOG_ENABLED", "bool", "WiFi watchdog", "Cycle the WiFi interface when the router stops answering."),
    ("INTERVAL",          "int",  "Poll interval (s)", "Seconds between monitor checks."),
]

# monitor.conf is sourced by the shell scripts, so a value must never be able
# to hold shell syntax: text settings only take the characters listed here,
# and numbers must be inside their range.
SAFE_TEXT = {"EMAIL_TO": re.compile(r"[A-Za-z0-9._%+@,-]{0,254}")}
LIMITS = {
    "EMAIL_COOLDOWN": (0, 604800), "TEMP_WARN": (1, 150), "TEMP_CRIT": (1, 150),
    "MEM_WARN": (1, 100), "DISK_WARN": (1, 100), "DISK_CRIT": (1, 100),
    "CPU_LOAD_WARN": (0.01, 100), "WIFI_WARN": (-120, 0), "INTERVAL": (5, 86400),
}
MAX_BODY = 64 * 1024

# The shared login of all Papa apps (see github papalogin). PapaStuff reads /api/stats with its own ticket.
PAPA = PapaAuth("papamonitor", version=VERSION, manage=[("POST", "/api/config")], services=["/api/stats"],
                features=[("POST", "/api/config", "Change the settings")])

def read_config():
    """Parse monitor.conf into a {key: value} dict. Unknown lines ignored."""
    cfg = {}
    if not os.path.exists(CONFIG_FILE):
        return cfg
    with open(CONFIG_FILE) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            val = val.split("#", 1)[0].strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            cfg[key.strip()] = val
    return cfg

def write_config(updates):
    """Rewrite monitor.conf, replacing only whitelisted keys. Preserves all
    other lines/comments verbatim so user formatting survives a save."""
    allowed = {k: t for k, t, _, _ in EDITABLE_CONFIG}
    # Coerce + validate before touching disk; ValueError names the bad setting.
    clean = {}
    for k, raw in updates.items():
        if k not in allowed:
            continue
        t = allowed[k]
        if t == "bool":
            clean[k] = "true" if str(raw).lower() in ("true", "1", "yes", "on") else "false"
        elif t in ("int", "float"):
            try:
                num = int(raw) if t == "int" else float(raw)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{k} must be a number") from None
            low, high = LIMITS[k]
            if not low <= num <= high:  # also refuses nan and inf
                raise ValueError(f"{k} must be between {low} and {high}")
            clean[k] = str(num)
        else:
            text = str(raw).strip()
            if not SAFE_TEXT[k].fullmatch(text):
                raise ValueError(f"{k} has characters that are not allowed")
            clean[k] = text

    if not os.path.exists(CONFIG_FILE):
        return False

    with open(CONFIG_FILE) as f:
        lines = f.readlines()

    seen = set()
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in clean:
            val = clean[key]
            # Quote strings, leave bool/numeric bare to match existing style.
            if allowed[key] == "str":
                out.append(f'{key}="{val}"\n')
            else:
                out.append(f'{key}={val}\n')
            seen.add(key)
        else:
            out.append(line)

    # Append any newly-set keys that weren't already in the file.
    for k, v in clean.items():
        if k in seen:
            continue
        if allowed[k] == "str":
            out.append(f'{k}="{v}"\n')
        else:
            out.append(f'{k}={v}\n')

    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.writelines(out)
    os.replace(tmp, CONFIG_FILE)
    return True

def run_cmd(*cmd, timeout=10):
    """Output of a program, "" when it is missing or fails. No shell: nothing here needs one, and each costs time."""
    if not shutil.which(cmd[0]):
        return ""
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout).stdout.decode(errors="replace").strip()
    except Exception:
        return ""


def read_file(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def cpu_times():
    v = [int(x) for x in read_file("/proc/stat").split("\n", 1)[0].split()[1:9]]
    return sum(v), v[3]  # all, idle


def get_cpu_pct():
    a = cpu_times()
    time.sleep(0.3)
    b = cpu_times()
    return f"{100 * (1 - (b[1] - a[1]) / max(1, b[0] - a[0])):.1f}"


def get_live_stats():
    vc = run_cmd("vcgencmd", "measure_temp")
    temp = "".join(re.findall(r"[0-9.]+", vc)[:1])
    throttled = run_cmd("vcgencmd", "get_throttled").partition("=")[2]
    load = " ".join(read_file("/proc/loadavg").split()[:3])
    mem, swap = [], []
    for line in run_cmd("free", "-m").splitlines():
        p = line.split()
        if p[0] == "Mem:":
            mem = [p[2], p[1]]
        elif p[0] == "Swap:":
            swap = [p[2], p[1]]
    uptime_str = run_cmd("uptime", "-p")
    uptime_since = run_cmd("uptime", "-s")
    iw = run_cmd("iwconfig", "wlan0")
    m = re.search(r"Signal level=(-?\d+)", iw)
    wifi = m.group(1) if m else ""
    m = re.search(r'ESSID:"([^"]+)"', iw)
    wifi_essid = m.group(1) if m else ""
    hostname = socket.gethostname()
    ip = (run_cmd("hostname", "-I").split() or [""])[0]
    kernel = os.uname().release
    cpuinfo = read_file("/proc/cpuinfo")
    m = re.search(r"^Model\s*:\s*(.+)$", cpuinfo, re.M) or re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.M)
    cpu_model = m.group(1).strip() if m else ""
    num_cores = str(len(os.sched_getaffinity(0)))
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', read_file("/etc/os-release"), re.M)
    os_name = m.group(1) if m else ""

    disks = []
    df_out = run_cmd("df", "-h", "--output=source,fstype,size,used,avail,pcent,target")
    for line in df_out.splitlines()[1:]:
        parts = line.split(None, 6)
        if len(parts) >= 7 and not parts[0].startswith("tmpfs") and not parts[0].startswith("devtmpfs"):
            disks.append({
                "device": parts[0],
                "fstype": parts[1],
                "size": parts[2],
                "used": parts[3],
                "avail": parts[4],
                "pct": int(parts[5].rstrip("%")) if parts[5][:1].isdigit() else 0,
                "mount": parts[6],
            })

    top_procs = []
    ps_out = run_cmd("ps", "aux", "--sort=-%cpu")
    for line in ps_out.splitlines()[1:8]:
        parts = line.split(None, 10)
        if len(parts) >= 11:
            top_procs.append({
                "user": parts[0], "cpu": parts[2], "mem": parts[3],
                "pid": parts[1], "cmd": parts[10][:80],
            })

    return {
        "hostname": hostname, "ip": ip, "kernel": kernel, "os": os_name,
        "cpu_model": cpu_model, "num_cores": num_cores,
        "temp": temp, "load": load,
        "mem_used": mem[0] if mem else "0", "mem_total": mem[1] if len(mem) > 1 else "0",
        "swap_used": swap[0] if swap else "0", "swap_total": swap[1] if len(swap) > 1 else "0",
        "uptime": uptime_str, "uptime_since": uptime_since,
        "wifi_signal": wifi, "wifi_essid": wifi_essid,
        "throttled": throttled,
        "disks": disks, "top_procs": top_procs,
    }

def get_log_history(log):
    entries = []
    if log:
        for line in log:
            line = line.strip()
            if "| temp=" not in line:
                continue
            m = re.match(
                r'([\d-]+ [\d:]+) \| temp=([\d.]+).*cpu=([\d.]+)%.*load=([\d.]+).*mem=(\d+)/(\d+).*disk=(\d+)%.*wifi=(-?\d+)',
                line
            )
            if m:
                entries.append({
                    "time": m.group(1), "temp": float(m.group(2)),
                    "cpu": float(m.group(3)), "load": float(m.group(4)),
                    "mem_used": int(m.group(5)), "mem_total": int(m.group(6)),
                    "disk_pct": int(m.group(7)), "wifi": int(m.group(8)),
                })
    return entries

def get_old_log_history(log):
    """Parse old-format log lines from before the monitor upgrade."""
    entries = []
    if log:
        for line in log:
            line = line.strip()
            if "temp=temp=" in line:
                m = re.match(
                    r'(\w+ \d+ \w+ [\d:]+ \w+ \d+) \| temp=temp=([\d.]+).*mem=(\d+)/(\d+)MB.*wifi=level=(-?\d+)',
                    line
                )
                if m:
                    entries.append({
                        "time": m.group(1), "temp": float(m.group(2)),
                        "cpu": 0, "load": 0,
                        "mem_used": int(m.group(3)), "mem_total": int(m.group(4)),
                        "disk_pct": 0, "wifi": int(m.group(5)),
                    })
    return entries

_boots = [0, ""]


def list_boots():
    """journalctl reads the whole journal for this: seconds on a small Pi, and it only changes when the computer starts."""
    if time.time() - _boots[0] > 3600 or not _boots[1]:
        _boots[:] = time.time(), run_cmd("journalctl", "--list-boots", "--no-pager", timeout=30)
    return _boots[1]


def get_boots():
    boots = []
    try:
        with open(BOOTS_LOG) as f:
            boots = [l.strip() for l in f.readlines() if l.strip()]
    except FileNotFoundError:
        pass
    return {"log": boots, "journalctl": list_boots()}

def get_uptimes(n=10):
    """Longest uptimes from uptimes.tsv (written by monitor.sh), plus where the
    running boot ranks and how long until it beats the record."""
    try:
        rows = uptimes.ranked()
    except Exception:
        rows = []
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    def out(r):
        return {"rank": r["rank"], "uptime": format_uptime(r["seconds"]),
                "start": fmt(r["start"]), "end": None if r["current"] else fmt(r["end"]),
                "kernel": r["kernel"], "current": r["current"]}
    cur = next((r for r in rows if r["current"]), None)
    res = {"top": [out(r) for r in rows[:n]], "total": len(rows),
           "current": out(cur) if cur else None, "to_record": None}
    if cur and rows[0] is not cur:
        res["to_record"] = format_uptime(rows[0]["seconds"] - cur["seconds"])
    return res

WATCHED_SERVICES = [
    {"name": "Jellyfin",    "port": 8096, "container": "jellyfin",      "install_path": os.path.expanduser("~/jellyfin")},
    {"name": "Immich",      "port": 2283, "container": "immich_server", "health": "/api/server/ping", "install_path": os.path.expanduser("~/immich-app")},
    {"name": "PapaBackup",  "port": 9999, "health": "/api/health", "install_path": os.path.expanduser("~/papabackup")},
    {"name": "PapaMonitor", "port": 8088, "self": True},
    {"name": "PapaStuff",   "port": 80,   "health": "/api/health", "install_path": os.path.expanduser("~/papastuff")},
    {"name": "PapaFrame",   "port": 8000, "health": "/api/health", "install_path": os.path.expanduser("~/papaframe")},
    {"name": "PapaStreams", "port": 3000, "health": "/api/health", "install_path": os.path.expanduser("~/papastreams")},
    {"name": "PapaBookmarks", "port": 6001, "health": "/api/health", "install_path": os.path.expanduser("~/papabookmarks")},
    {"name": "PapaRecipes", "port": 6002, "health": "/api/health", "install_path": os.path.expanduser("~/paparecipes")},
    {"name": "PapaSecurity", "port": 9998, "health": "/api/health", "install_path": os.path.expanduser("~/papasecurity")},
    {"name": "PapaLogin",   "port": 9997, "health": "/papa/api/health", "install_path": os.path.expanduser("~/papalogin")},
]

def format_uptime(secs):
    days = secs // 86400
    hours = (secs % 86400) // 3600
    mins = (secs % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"

def extra_services():
    """Host-specific services from EXTRA_SERVICES in monitor.conf:
    "name|[host:]port|health_path|restart_cmd;..." (restart_cmd is the
    watchdog's). With a host, the service lives on another machine: it is
    checked over the network and shown without a PID or uptime."""
    out = []
    for item in read_config().get("EXTRA_SERVICES", "").split(";"):
        parts = [p.strip() for p in item.split("|")]
        if len(parts) < 2 or not parts[0]:
            continue
        host, _, port = parts[1].rpartition(":")
        if not port.isdigit():
            continue
        health = parts[2] if len(parts) > 2 and parts[2] else "/"
        svc = {"name": parts[0], "port": int(port), "health": health}
        if host:
            svc["host"] = host
        out.append(svc)
    return out

def is_up(svc):
    """Up means that it answers: "log in first" or "not found" also comes from a running service."""
    try:
        with urllib.request.urlopen(f"http://{svc.get('host', 'localhost')}:{svc['port']}{svc.get('health', '/')}", timeout=5):
            return True
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False


def listening_pids():
    """{port: pid} of everything that listens, with one call instead of one per service."""
    out = {}
    for line in run_cmd("sudo", "-n", "ss", "-tlnpH").splitlines():
        p, m = line.split(), re.search(r"pid=(\d+)", line)
        if m and len(p) > 3:
            out.setdefault(p[3].rsplit(":", 1)[-1], m.group(1))
    return out


def running_for(pids):
    """{pid: seconds}"""
    rows = run_cmd("ps", "-o", "pid=,etimes=", "-p", ",".join(pids)).splitlines() if pids else []
    return {p: int(t) for p, t in (r.split() for r in rows)}


def containers_up(names):
    """{container: seconds}"""
    out = {}
    text = run_cmd("sudo", "-n", "docker", "inspect", "-f", "{{.Name}} {{.State.StartedAt}}", *names) if names else ""
    for line in text.splitlines():
        name, _, started = line.partition(" ")
        try:
            out[name.lstrip("/")] = int(time.time() - datetime.strptime(started[:19] + "+0000", "%Y-%m-%dT%H:%M:%S%z").timestamp())
        except ValueError:
            pass
    return out


def get_service_status():
    known = []
    for svc in WATCHED_SERVICES + extra_services():
        paths = [svc["install_path"]] if svc.get("install_path") else []
        known.append((svc, not paths or any(os.path.exists(p) for p in paths)))
    here = [svc for svc, installed in known if installed]
    with ThreadPoolExecutor(max_workers=8) as pool:
        up = dict(zip(map(id, here), pool.map(lambda v: v.get("self") or is_up(v), here)))
        ports = pool.submit(listening_pids)
        boxes = pool.submit(containers_up, [v["container"] for v in here if v.get("container")])
        ports, boxes = ports.result(), boxes.result()
    pid_of = lambda v: str(os.getpid()) if v.get("self") else ports.get(str(v["port"]))
    ages = running_for([p for p in (pid_of(v) for v in here if not v.get("host") and not v.get("container")) if p])
    services = []
    for svc, installed in known:
        entry = {"name": svc["name"], "port": svc["port"], "uptime": "—", "pid": "—"}
        if svc.get("host"):
            entry["host"] = svc["host"]
        if not installed:
            entry["status"] = "n/a"
        else:
            entry["status"] = "up" if up[id(svc)] else "down"
            if svc.get("host"):
                entry["pid"] = "remote"  # no local process to inspect
            elif svc.get("container"):
                if svc["container"] in boxes:
                    entry["pid"], entry["uptime"] = svc["container"], format_uptime(boxes[svc["container"]])
            elif pid_of(svc):
                entry["pid"] = pid_of(svc)
                entry["uptime"] = format_uptime(ages[entry["pid"]]) if entry["pid"] in ages else "unknown"
        services.append(entry)
    return services


def get_outside():
    """What outside.py found: outside services and the daily look at the pages. None where it doesn't run."""
    try:
        with open(OUTSIDE_FILE) as f:
            s = json.load(f)
        rows = [{k: c.get(k) for k in ("app", "what", "who", "ok", "says", "at", "since", "fails", "kind")} for c in s["checks"].values()]
        return {"at": s.get("at"), "late": time.time() - s.get("at", 0) > 3 * 3600, "internet": s.get("internet", True),
                "checks": sorted(rows, key=lambda c: (c["ok"], c["kind"] == "page", c["app"], c["what"]))}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def get_warnings(log):
    return [line.strip() for line in log if "WARNING" in line or "ALERT" in line or "BOOT" in line][-30:]


def all_stats():
    try:
        with open(MONITOR_LOG, errors="replace") as f:
            log = list(collections.deque(f, 1500))
    except OSError:
        log = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        services, boots, cpu = pool.submit(get_service_status), pool.submit(get_boots), pool.submit(get_cpu_pct)
        live = get_live_stats()
        live["cpu_pct"] = cpu.result()
        return {
            "live": live,
            "services": services.result(),
            "outside": get_outside(),
            "history": get_log_history(log[-120:]),
            "old_history": get_old_log_history(log),
            "boots": boots.result(),
            "uptimes": get_uptimes(),
            "warnings": get_warnings(log[-200:]),
        }


_stats, _stats_lock = [0, None], threading.Lock()


def cached_stats():
    """One answer serves everybody who asks within 5 seconds (several open pages, PapaStuff)."""
    with _stats_lock:
        if time.time() - _stats[0] > 5:
            _stats[1] = all_stats()
            _stats[0] = time.time()
        return _stats[1]


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>papaMonitor</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><circle cx='50' cy='50' r='48' fill='%234fc3f7'/><text x='50' y='68' font-size='62' font-weight='bold' font-family='Arial,sans-serif' fill='white' text-anchor='middle'>P</text></svg>">
<style>
  :root {
    --bg: #0f1117; --card: #1a1d27; --border: #2a2d3a;
    --text: #e0e0e0; --dim: #888; --accent: #4fc3f7;
    --green: #66bb6a; --yellow: #fdd835; --orange: #ffa726; --red: #ef5350;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: 'SF Mono', 'Consolas', 'Fira Code', monospace; background: var(--bg); color: var(--text); font-size: 14px; }
  .header { background: var(--card); border-bottom: 1px solid var(--border); padding: 16px 24px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }
  .header h1 { font-size: 20px; font-weight: 400; }
  .header h1 b { font-weight: 700; }
  .header h1 span { color: var(--accent); }
  .meta { color: var(--dim); font-size: 12px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(340px, 100%), 1fr)); gap: 16px; padding: 16px 24px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }
  .card h2 { font-size: 13px; color: var(--dim); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 12px; }
  .stat-row { display: flex; justify-content: space-between; padding: 6px 0; border-bottom: 1px solid var(--border); }
  .stat-row:last-child { border-bottom: none; }
  .stat-label { color: var(--dim); }
  .stat-value { font-weight: 600; }
  .bar-container { background: #222; border-radius: 4px; height: 20px; margin: 4px 0; overflow: hidden; }
  .bar { height: 100%; border-radius: 4px; transition: width 0.5s; display: flex; align-items: center; padding-left: 8px; font-size: 11px; font-weight: 600; min-width: 30px; }
  .bar.green { background: var(--green); }
  .bar.yellow { background: var(--yellow); color: #333; }
  .bar.orange { background: var(--orange); color: #333; }
  .bar.red { background: var(--red); }
  .disk-entry { margin-bottom: 12px; }
  .disk-header { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 2px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; color: var(--dim); padding: 4px 8px; border-bottom: 1px solid var(--border); }
  td { padding: 4px 8px; border-bottom: 1px solid var(--border); }
  .warn-line { font-size: 12px; padding: 3px 0; border-bottom: 1px solid var(--border); word-break: break-all; }
  .warn-line:last-child { border-bottom: none; }
  .chart-area { width: 100%; height: 120px; position: relative; }
  canvas { width: 100% !important; height: 120px !important; }
  .full-width { grid-column: 1 / -1; }
  .refresh-note { color: var(--dim); font-size: 11px; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }
  .badge-ok { background: #1b3a1b; color: var(--green); }
  .badge-warn { background: #3a3a1b; color: var(--yellow); }
  .badge-crit { background: #3a1b1b; color: var(--red); }
  .badge-na { background: #2a2a2a; color: #666; }
  @media (max-width: 600px) { .grid { padding: 8px; gap: 8px; } .header { padding: 12px; } }
</style>
</head>
<body>
<div class="header">
  <h1><span>&#9679;</span> papa<b>Monitor</b></h1>
  <div class="meta">
    <span id="hostname"></span> &middot; <span id="ip"></span> &middot;
    <span class="refresh-note">auto-refresh 30s</span>
  </div>
</div>
<div class="grid">

  <div class="card">
    <h2>System</h2>
    <div class="stat-row"><span class="stat-label">Host</span><span class="stat-value" id="s-host"></span></div>
    <div class="stat-row"><span class="stat-label">IP</span><span class="stat-value" id="s-ip"></span></div>
    <div class="stat-row"><span class="stat-label">Kernel</span><span class="stat-value" id="s-kernel"></span></div>
    <div class="stat-row"><span class="stat-label">CPU</span><span class="stat-value" id="s-cpu-model"></span></div>
    <div class="stat-row"><span class="stat-label">Cores</span><span class="stat-value" id="s-cores"></span></div>
    <div class="stat-row"><span class="stat-label">Uptime</span><span class="stat-value" id="s-uptime"></span></div>
    <div class="stat-row"><span class="stat-label">Since</span><span class="stat-value" id="s-since"></span></div>
    <div class="stat-row"><span class="stat-label">Throttled</span><span class="stat-value" id="s-throttled"></span></div>
  </div>

  <div class="card">
    <h2>CPU &amp; Temperature</h2>
    <div class="stat-row"><span class="stat-label">Temperature</span><span class="stat-value" id="s-temp"></span></div>
    <div class="bar-container"><div class="bar" id="bar-temp"></div></div>
    <div class="stat-row"><span class="stat-label">CPU Usage</span><span class="stat-value" id="s-cpu"></span></div>
    <div class="bar-container"><div class="bar" id="bar-cpu"></div></div>
    <div class="stat-row"><span class="stat-label">Load Avg</span><span class="stat-value" id="s-load"></span></div>
  </div>

  <div class="card">
    <h2>Memory</h2>
    <div class="stat-row"><span class="stat-label">RAM</span><span class="stat-value" id="s-mem"></span></div>
    <div class="bar-container"><div class="bar" id="bar-mem"></div></div>
    <div class="stat-row"><span class="stat-label">Swap</span><span class="stat-value" id="s-swap"></span></div>
    <div class="bar-container"><div class="bar" id="bar-swap"></div></div>
  </div>

  <div class="card">
    <h2>Network</h2>
    <div class="stat-row"><span class="stat-label">WiFi ESSID</span><span class="stat-value" id="s-essid"></span></div>
    <div class="stat-row"><span class="stat-label">Signal</span><span class="stat-value" id="s-wifi"></span></div>
    <div class="bar-container"><div class="bar" id="bar-wifi"></div></div>
  </div>

  <div class="card full-width">
    <h2>Services</h2>
    <table>
      <thead><tr><th>Service</th><th>Port</th><th>Status</th><th>PID</th><th>Uptime</th></tr></thead>
      <tbody id="services"></tbody>
    </table>
  </div>

  <div class="card full-width" id="outside-card" hidden>
    <h2>Outside services and pages</h2>
    <p class="meta" id="outside-note" style="margin-bottom:8px"></p>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>What</th><th>Status</th><th>Checked</th></tr></thead>
      <tbody id="outside"></tbody>
    </table></div>
  </div>

  <div class="card full-width">
    <h2>Drives</h2>
    <div id="drives"></div>
  </div>

  <div class="card full-width">
    <h2>Top Processes</h2>
    <table>
      <thead><tr><th>PID</th><th>User</th><th>CPU%</th><th>MEM%</th><th>Command</th></tr></thead>
      <tbody id="procs"></tbody>
    </table>
  </div>

  <div class="card full-width">
    <h2>Temperature History</h2>
    <div class="chart-area"><canvas id="chart-temp"></canvas></div>
  </div>

  <div class="card full-width">
    <h2>CPU &amp; Memory History</h2>
    <div class="chart-area"><canvas id="chart-cpu-mem"></canvas></div>
  </div>

  <div class="card full-width">
    <h2>Longest Uptimes</h2>
    <div id="uptime-now" style="font-size:13px;margin-bottom:8px;"></div>
    <table>
      <thead><tr><th>#</th><th>Uptime</th><th>Started</th><th>Ended</th><th>Kernel</th></tr></thead>
      <tbody id="uptimes"></tbody>
    </table>
  </div>

  <div class="card full-width">
    <h2>Boot History</h2>
    <div id="boots" style="font-size:12px;"></div>
  </div>

  <div class="card full-width">
    <h2>Recent Warnings &amp; Alerts</h2>
    <div id="warnings"></div>
  </div>

  <div class="card full-width">
    <h2>Settings</h2>
    <div id="settings-form" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:12px;"></div>
    <div style="margin-top:14px; display:flex; align-items:center; gap:12px;">
      <button id="settings-save" style="background:var(--accent); color:#fff; border:none; padding:8px 18px; border-radius:6px; font-weight:600; cursor:pointer; font-family:inherit;">Save</button>
      <span id="settings-status" style="color:var(--dim); font-size:12px;"></span>
    </div>
    <p style="color:var(--dim); font-size:11px; margin-top:10px;">
      Changes take effect on the next monitor tick (within ~60s). No service restart needed.
    </p>
  </div>

</div>

<script>
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');

function barColor(pct) {
  if (pct < 60) return 'green';
  if (pct < 80) return 'yellow';
  if (pct < 90) return 'orange';
  return 'red';
}

function setBar(id, pct, label) {
  const el = document.getElementById(id);
  el.style.width = Math.max(pct, 3) + '%';
  el.className = 'bar ' + barColor(pct);
  el.textContent = label || (pct + '%');
}

function wifiPct(dbm) {
  // -30 = best, -90 = worst
  return Math.max(0, Math.min(100, (dbm + 90) / 60 * 100));
}

function tempPct(t) { return Math.max(0, Math.min(100, (t / 85) * 100)); }

function drawChart(canvasId, labels, datasets) {
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext('2d');
  const W = canvas.width = canvas.offsetWidth * 2;
  const H = canvas.height = 240;
  ctx.clearRect(0, 0, W, H);

  const pad = {top: 20, bottom: 25, left: 45, right: 15};
  const cw = W - pad.left - pad.right;
  const ch = H - pad.top - pad.bottom;

  let globalMin = Infinity, globalMax = -Infinity;
  for (const ds of datasets) {
    for (const v of ds.data) { globalMin = Math.min(globalMin, v); globalMax = Math.max(globalMax, v); }
  }
  const range = globalMax - globalMin || 1;
  globalMin -= range * 0.1; globalMax += range * 0.1;
  const yRange = globalMax - globalMin;

  ctx.strokeStyle = '#2a2d3a'; ctx.lineWidth = 1;
  ctx.font = '20px monospace'; ctx.fillStyle = '#666';
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (ch / 4) * i;
    ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
    const val = globalMax - (yRange / 4) * i;
    ctx.fillText(val.toFixed(0), 4, y + 5);
  }

  const step = labels.length > 1 ? cw / (labels.length - 1) : 0;
  // time labels
  ctx.fillStyle = '#555'; ctx.font = '18px monospace';
  const labelSkip = Math.ceil(labels.length / 8);
  for (let i = 0; i < labels.length; i += labelSkip) {
    const x = pad.left + i * step;
    const short = labels[i].split(' ').pop() || labels[i];
    ctx.fillText(short.substring(0, 5), x - 15, H - 4);
  }

  for (const ds of datasets) {
    ctx.beginPath(); ctx.strokeStyle = ds.color; ctx.lineWidth = 2.5;
    for (let i = 0; i < ds.data.length; i++) {
      const x = pad.left + i * step;
      const y = pad.top + ch - ((ds.data[i] - globalMin) / yRange) * ch;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
    // legend
    const li = datasets.indexOf(ds);
    ctx.fillStyle = ds.color; ctx.font = 'bold 20px monospace';
    ctx.fillText(ds.label, pad.left + li * 120, 14);
  }
}

const ago = t => { const m = Math.max(0, Math.round((Date.now() / 1000 - t) / 60)); return m < 1 ? 'just now' : m < 90 ? m + ' min ago' : m < 2880 ? Math.round(m / 60) + ' h ago' : Math.round(m / 1440) + ' days ago'; };
function showOutside(o) {
  document.getElementById('outside-card').hidden = !o;
  if (!o) return;
  const bad = o.checks.filter(c => !c.ok).length;
  document.getElementById('outside-note').textContent = o.late ? 'The last round was ' + ago(o.at) + ': the hourly check does not run.'
    : !o.internet ? 'No internet at the last round, so nothing was judged.' : (bad ? bad + ' of ' + o.checks.length + ' need a look.' : 'All ' + o.checks.length + ' work.') + ' Services are checked every hour or a few times a day, pages once a day and after a change.';
  document.getElementById('outside').replaceChildren(...o.checks.map(c => {
    const tr = document.createElement('tr'), cell = (...x) => { const td = document.createElement('td'); td.append(...x); tr.append(td); return td; };
    const badge = document.createElement('span'); badge.className = 'badge ' + (c.ok ? 'badge-ok' : c.fails > 1 ? 'badge-crit' : 'badge-warn'); badge.textContent = c.ok ? 'Works' : c.fails > 1 ? 'Doesn\u2019t work' : 'Failed once';
    cell(c.app + ': ' + c.what.replace(/^The /, 'the ') + (c.who ? ' (' + c.who + ')' : '')); cell(badge, c.ok ? '' : ' ' + c.says + ' Since ' + ago(c.since) + '.'); cell(ago(c.at)).style.whiteSpace = 'nowrap';
    return tr;
  }));
}

async function refresh() {
  try {
    const res = await fetch('/api/stats');
    const d = await res.json();

    document.getElementById('hostname').textContent = d.live.hostname;
    document.getElementById('ip').textContent = d.live.ip;
    document.getElementById('s-host').textContent = d.live.hostname;
    document.getElementById('s-ip').textContent = d.live.ip;
    document.getElementById('s-kernel').textContent = d.live.kernel;
    document.getElementById('s-cpu-model').textContent = d.live.cpu_model;
    document.getElementById('s-cores').textContent = d.live.num_cores;
    document.getElementById('s-uptime').textContent = d.live.uptime;
    document.getElementById('s-since').textContent = d.live.uptime_since;

    const thr = d.live.throttled;
    const thrEl = document.getElementById('s-throttled');
    if (thr === '0x0') { thrEl.innerHTML = '<span class="badge badge-ok">None</span>'; }
    else { thrEl.innerHTML = '<span class="badge badge-crit">' + esc(thr) + '</span>'; }

    const temp = parseFloat(d.live.temp) || 0;
    document.getElementById('s-temp').textContent = temp + '°C';
    setBar('bar-temp', tempPct(temp), temp + '°C');

    const cpu = parseFloat(d.live.cpu_pct) || 0;
    document.getElementById('s-cpu').textContent = cpu.toFixed(1) + '%';
    setBar('bar-cpu', cpu, cpu.toFixed(1) + '%');
    document.getElementById('s-load').textContent = d.live.load;

    const mu = parseInt(d.live.mem_used), mt = parseInt(d.live.mem_total);
    const mp = mt > 0 ? Math.round(mu / mt * 100) : 0;
    document.getElementById('s-mem').textContent = mu + ' / ' + mt + ' MB (' + mp + '%)';
    setBar('bar-mem', mp, mp + '%');

    const su = parseInt(d.live.swap_used), st_ = parseInt(d.live.swap_total);
    const sp = st_ > 0 ? Math.round(su / st_ * 100) : 0;
    document.getElementById('s-swap').textContent = su + ' / ' + st_ + ' MB (' + sp + '%)';
    setBar('bar-swap', sp, sp + '%');

    const wifi = parseInt(d.live.wifi_signal) || -90;
    document.getElementById('s-essid').textContent = d.live.wifi_essid || '—';
    document.getElementById('s-wifi').textContent = wifi + ' dBm';
    setBar('bar-wifi', wifiPct(wifi), wifi + ' dBm');

    // drives
    let dhtml = '';
    for (const dk of d.live.disks) {
      const c = barColor(dk.pct);
      dhtml += '<div class="disk-entry">' +
        '<div class="disk-header"><span>' + esc(dk.device) + ' → ' + esc(dk.mount) + ' (' + esc(dk.fstype) + ')</span>' +
        '<span>' + esc(dk.used) + ' / ' + esc(dk.size) + ' (' + dk.pct + '%)</span></div>' +
        '<div class="bar-container"><div class="bar ' + c + '" style="width:' + Math.max(dk.pct,3) + '%">' + dk.pct + '%</div></div></div>';
    }
    document.getElementById('drives').innerHTML = dhtml;

    // procs
    let phtml = '';
    for (const p of d.live.top_procs) {
      phtml += '<tr><td>' + esc(p.pid) + '</td><td>' + esc(p.user) + '</td><td>' + esc(p.cpu) + '</td><td>' + esc(p.mem) + '</td><td>' + esc(p.cmd) + '</td></tr>';
    }
    document.getElementById('procs').innerHTML = phtml;

    // charts
    const hist = d.history.length > 0 ? d.history : d.old_history;
    if (hist.length > 2) {
      const labels = hist.map(h => h.time);
      drawChart('chart-temp', labels, [
        {label: 'Temp °C', color: '#ef5350', data: hist.map(h => h.temp)},
      ]);
      drawChart('chart-cpu-mem', labels, [
        {label: 'CPU %', color: '#4fc3f7', data: hist.map(h => h.cpu)},
        {label: 'MEM %', color: '#66bb6a', data: hist.map(h => h.mem_total > 0 ? (h.mem_used / h.mem_total * 100) : 0)},
      ]);
    }

    // boots
    let bhtml = '';
    if (d.boots.log.length > 0) {
      for (const b of d.boots.log) {
        const cls = b.includes('UNEXPECTED') || b.includes('CRASH') || b.includes('POWER') ? 'badge-crit' :
                    b.includes('USER_REBOOT') || b.includes('USER_SHUTDOWN') ? 'badge-ok' : 'badge-warn';
        bhtml += '<div class="warn-line"><span class="badge ' + cls + '">' +
          (b.match(/BOOT: (\w+)/)||[,''])[1] + '</span> ' + esc(b) + '</div>';
      }
    }
    if (d.boots.journalctl) { bhtml += '<pre style="color:#888;margin-top:8px;font-size:11px">' + esc(d.boots.journalctl) + '</pre>'; }
    document.getElementById('boots').innerHTML = bhtml || '<span style="color:#666">No boot records yet</span>';

    // longest uptimes
    const u = d.uptimes;
    let unow = '<span style="color:#666">No uptime records yet</span>';
    if (u.current) {
      unow = 'This boot: <b>' + u.current.uptime + '</b> &middot; #' + u.current.rank + ' of ' + u.total + ' boots &middot; ' +
        (u.to_record ? u.to_record + ' more to beat the record' : '<span class="badge badge-ok">RECORD</span>');
    }
    document.getElementById('uptime-now').innerHTML = unow;
    let uhtml = '';
    for (const r of u.top) {
      const ended = r.current ? '<span class="badge badge-ok">RUNNING</span>' : r.end;
      uhtml += '<tr' + (r.current ? ' style="background:#16251a"' : '') + '><td>' + r.rank + '</td><td style="font-weight:600">' +
        r.uptime + '</td><td>' + r.start + '</td><td>' + ended + '</td><td>' + esc(r.kernel || '—') + '</td></tr>';
    }
    document.getElementById('uptimes').innerHTML = uhtml;

    // services
    let shtml = '';
    const host = location.hostname;
    for (const s of d.services) {
      let badge;
      if (s.status === 'up') badge = '<span class="badge badge-ok">UP</span>';
      else if (s.status === 'n/a') badge = '<span class="badge badge-na">N/A</span>';
      else badge = '<span class="badge badge-crit">DOWN</span>';
      let nameCell;
      if (s.status === 'up') {
        const url = 'http://' + (s.host || host) + (s.port === 80 ? '' : ':' + s.port) + '/';
        nameCell = '<a href="' + esc(url) + '" target="_blank" style="color:var(--accent);text-decoration:none;font-weight:600;">' + esc(s.name) + '</a>';
      } else {
        nameCell = '<span style="font-weight:600;">' + esc(s.name) + '</span>';
      }
      shtml += '<tr><td>' + nameCell + '</td><td>' + (s.host ? esc(s.host) + ':' : '') + s.port + '</td><td>' + badge + '</td><td>' + esc(s.pid || '—') + '</td><td>' + esc(s.uptime || '—') + '</td></tr>';
    }
    document.getElementById('services').innerHTML = shtml;
    showOutside(d.outside);

    // warnings
    let whtml = '';
    for (const w of d.warnings) {
      whtml += '<div class="warn-line">' + esc(w) + '</div>';
    }
    document.getElementById('warnings').innerHTML = whtml || '<span style="color:#666">No recent warnings</span>';

  } catch(e) { console.error('refresh failed', e); }
}

refresh();
setInterval(refresh, 30000);

// ── Settings form ────────────────────────────────────────────────
async function loadSettings() {
  try {
    const res = await fetch('/api/config');
    const d = await res.json();
    const form = document.getElementById('settings-form');
    let html = '';
    for (const f of d.schema) {
      const v = d.values[f.key] ?? '';
      let input;
      if (f.type === 'bool') {
        const checked = (String(v).toLowerCase() === 'true') ? 'checked' : '';
        input = '<label style="display:flex;align-items:center;gap:8px;cursor:pointer;">' +
          '<input type="checkbox" data-key="' + f.key + '" data-type="bool" ' + checked + ' style="width:18px;height:18px;cursor:pointer;">' +
          '<span style="font-size:13px;">' + (checked ? 'Enabled' : 'Disabled') + '</span></label>';
      } else {
        const t = (f.type === 'int' || f.type === 'float') ? 'number' : 'text';
        const step = f.type === 'float' ? '0.01' : '1';
        input = '<input type="' + t + '" ' + (t==='number'?'step="'+step+'"':'') +
          ' data-key="' + f.key + '" data-type="' + f.type + '" value="' + esc(v) +
          '" style="background:#222;border:1px solid var(--border);color:var(--text);padding:6px 8px;border-radius:4px;font-family:inherit;font-size:13px;width:100%;box-sizing:border-box;">';
      }
      html += '<div style="display:flex;flex-direction:column;gap:4px;">' +
        '<label style="color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:0.5px;">' + f.label + '</label>' +
        input +
        '<span style="color:var(--dim);font-size:10px;">' + f.help + '</span>' +
        '</div>';
    }
    form.innerHTML = html;
    // Live-update the bool label as user toggles
    form.querySelectorAll('input[type=checkbox]').forEach(cb => {
      cb.addEventListener('change', () => {
        cb.nextElementSibling.textContent = cb.checked ? 'Enabled' : 'Disabled';
      });
    });
  } catch(e) {
    document.getElementById('settings-status').textContent = 'Failed to load: ' + e.message;
  }
}

document.getElementById('settings-save').addEventListener('click', async () => {
  const status = document.getElementById('settings-status');
  status.textContent = 'Saving…';
  const payload = {};
  document.querySelectorAll('#settings-form [data-key]').forEach(el => {
    const k = el.dataset.key;
    if (el.dataset.type === 'bool') payload[k] = el.checked;
    else payload[k] = el.value;
  });
  try {
    const res = await fetch('/api/config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    const d = await res.json();
    if (d.saved) {
      status.textContent = 'Saved — effective on next monitor tick';
      status.style.color = 'var(--green)';
      setTimeout(() => { status.style.color = 'var(--dim)'; status.textContent = ''; }, 5000);
    } else {
      status.textContent = 'Error: ' + (d.error || 'unknown');
      status.style.color = 'var(--red)';
    }
  } catch(e) {
    status.textContent = 'Save failed: ' + e.message;
    status.style.color = 'var(--red)';
  }
});

loadSettings();
</script>
<script src="/papa-login/bar.js?v=2" defer></script>
</body>
</html>"""


class Handler(PapaHandler, http.server.BaseHTTPRequestHandler):
    timeout = 30  # a client that stops talking must not hold a thread forever

    def log_message(self, format, *args):
        pass

    def end_headers(self):
        if not any(h.lower().startswith(b"cache-control:") for h in getattr(self, "_headers_buffer", [])):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _is_json(self):
        """Other websites can't send JSON here without a permission this server never gives."""
        return self.headers.get_content_type() == "application/json"

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not PAPA.handler(self):
            return
        self.path = self.path.split("?", 1)[0]
        if self.path == "/api/stats":
            self._json(200, cached_stats())
        elif self.path == "/api/config":
            cfg = read_config()
            self._json(200, {
                "schema": [{"key": k, "type": t, "label": lbl, "help": h}
                           for k, t, lbl, h in EDITABLE_CONFIG],
                "values": {k: cfg.get(k, "") for k, _, _, _ in EDITABLE_CONFIG},
            })
        elif self.path == "/" or self.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(HTML.encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if not PAPA.handler(self):
            return
        if self.path == "/api/config":
            if not self._is_json():
                self._json(403, {"error": "refused: not sent by this page"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_BODY:
                    self._json(413, {"error": "too large"})
                    return
                body = json.loads(self.rfile.read(length).decode() or "{}")
                ok = write_config(body if isinstance(body, dict) else {})
            except json.JSONDecodeError:
                self._json(400, {"error": "invalid JSON"})
                return
            except ValueError as e:
                self._json(400, {"error": str(e)})
                return
            if not ok:
                self._json(500, {"error": "config file missing"})
                return
            # Return the updated values so the UI can reconcile immediately.
            cfg = read_config()
            self._json(200, {
                "saved": True,
                "values": {k: cfg.get(k, "") for k, _, _, _ in EDITABLE_CONFIG},
            })
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Monitor dashboard running on http://0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
