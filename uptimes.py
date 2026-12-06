#!/usr/bin/env python3
"""Uptime records: how long each boot of this host stayed up.

One line per boot in uptimes.tsv (tab separated, no header):

    boot_id  start  end  kernel

start and end are epoch seconds. For the running boot, end is the last time
monitor.sh recorded it (every INTERVAL), so after a crash or power loss the
boot still keeps the uptime it reached. kernel is empty for boots the journal
cannot name a kernel for.

monitor.sh writes the same format itself, in awk (record_uptime), for the
per-loop update: starting Python every minute costs ~1 s of CPU on a Pi Zero.
Keep the two in step if the format changes.

    python3 uptimes.py record            # update the running boot
    python3 uptimes.py record --journal  # also import every boot the journal
                                         # still has (monitor.sh does this at
                                         # startup; it also sets the exact end
                                         # of the previous boot)
    python3 uptimes.py top [N]           # print the N longest uptimes

The file keeps boots after the journal has rotated them away. Stdlib only.
"""
import json
import os
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RECORDS = os.path.join(SCRIPT_DIR, "uptimes.tsv")


def read(path=RECORDS):
    """Return {boot_id: {"start", "end", "kernel"}}; unreadable lines are skipped."""
    recs = {}
    try:
        with open(path) as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 3:
                    continue
                try:
                    start, end = int(parts[1]), int(parts[2])
                except ValueError:
                    continue
                recs[parts[0]] = {"start": start, "end": end,
                                  "kernel": parts[3] if len(parts) > 3 else ""}
    except FileNotFoundError:
        pass
    return recs


def write(recs, path=RECORDS):
    """Write atomically (tmp + rename) so the dashboard never reads half a file."""
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        for bid, r in sorted(recs.items(), key=lambda kv: kv[1]["start"]):
            f.write(f"{bid}\t{r['start']}\t{r['end']}\t{r['kernel']}\n")
    os.replace(tmp, path)


def merge(recs, bid, start, end, kernel=""):
    """Widen a boot's record: earliest start, latest end, first known kernel."""
    r = recs.get(bid)
    if r is None:
        recs[bid] = {"start": start, "end": end, "kernel": kernel}
        return
    r["start"] = min(r["start"], start)
    r["end"] = max(r["end"], end)
    if kernel and not r["kernel"]:
        r["kernel"] = kernel


def current_boot():
    """(boot_id, boot epoch, kernel) of the running boot, read from /proc."""
    with open("/proc/sys/kernel/random/boot_id") as f:
        bid = f.read().strip().replace("-", "")  # journal writes it without dashes
    with open("/proc/stat") as f:
        btime = next(int(l.split()[1]) for l in f if l.startswith("btime "))
    return bid, btime, os.uname().release


def journal_boots():
    """[(boot_id, first, last)] from `journalctl --list-boots -o json`, in epoch
    seconds. Empty if the journal is not readable or this systemd is too old to
    print the boot list as JSON."""
    try:
        out = subprocess.run(["journalctl", "--list-boots", "-o", "json", "--no-pager"],
                             capture_output=True, text=True, timeout=60).stdout
        boots = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    res = []
    for b in boots if isinstance(boots, list) else []:
        try:
            res.append((b["boot_id"], int(b["first_entry"]) // 1_000_000,
                        int(b["last_entry"]) // 1_000_000))
        except (KeyError, TypeError, ValueError):
            continue
    return res


def journal_kernel(bid):
    """Kernel release of a past boot, from its first kernel message
    ("Linux version 6.8.0-149-generic ..."); "" if the journal lacks it."""
    try:
        p = subprocess.Popen(["journalctl", "-b", bid, "-k", "-o", "cat", "--no-pager", "-q"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return ""
    try:
        first = p.stdout.readline().split()
    finally:
        p.kill()
        p.wait()
    return first[2] if len(first) > 2 and first[:2] == ["Linux", "version"] else ""


def record(with_journal=False):
    recs = read()
    if with_journal:
        for bid, first, last in journal_boots():
            merge(recs, bid, first, last)
            if not recs[bid]["kernel"]:
                recs[bid]["kernel"] = journal_kernel(bid)
    bid, btime, kernel = current_boot()
    merge(recs, bid, btime, int(time.time()), kernel)
    write(recs)
    return recs


def ranked(recs=None):
    """All boots, longest uptime first, as dicts with boot_id/start/end/kernel/
    seconds/current/rank."""
    recs = read() if recs is None else recs
    try:
        cur = current_boot()[0]
    except OSError:
        cur = None
    now = int(time.time())
    rows = []
    for bid, r in recs.items():
        r = dict(r, boot_id=bid, current=(bid == cur))
        if r["current"]:
            r["end"] = max(r["end"], now)  # live, not as of the last record
        r["seconds"] = max(0, r["end"] - r["start"])
        rows.append(r)
    rows.sort(key=lambda r: r["seconds"], reverse=True)
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def _fmt(secs):
    d, rem = divmod(secs, 86400)
    return f"{d}d {rem // 3600}h {rem % 3600 // 60}m"


def main(argv):
    if len(argv) >= 2 and argv[1] == "record":
        record(with_journal="--journal" in argv[2:])
    elif len(argv) >= 2 and argv[1] == "top":
        n = int(argv[2]) if len(argv) > 2 else 10
        for r in ranked()[:n]:
            print(f"{r['rank']:>3}  {_fmt(r['seconds']):>12}  "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['start']))} -> "
                  f"{'running now' if r['current'] else time.strftime('%Y-%m-%d %H:%M', time.localtime(r['end']))}"
                  f"  {r['kernel']}")
    else:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
