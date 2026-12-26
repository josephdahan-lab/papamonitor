#!/usr/bin/env python3
"""Outside services: asks each one for one small thing, the way the app itself does, and checks that the answer is
right. "It answers" is not enough: OpenStreetMap once answered "200 OK" with a picture that said "Access blocked".
Also starts the daily check of the real pages (pagecheck/check.js), where that is installed.

    outside.py            one round, as the hourly timer does: checks, remembers, sends emails
    outside.py --now      every check now, printed; nothing is remembered and no email is sent
    outside.py --pages    the same, with the pages too

Nothing is restarted or repaired here: an outside service can't be repaired from this side.
A check only runs where its app is installed. Results: state/outside.json, shown on the dashboard.
"""
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
STATE = os.environ.get("OUTSIDE_STATE") or os.path.join(HERE, "state", "outside.json")
PAGECHECK = os.path.join(HERE, "pagecheck")
PAGES_HOUR = 11       # UTC: the pages are checked at the first round after this hour
TELL_AFTER = 2        # failures in a row before an email
BROWSER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
RECIPES = {"User-Agent": "Mozilla/5.0 (compatible; recipe-reader/1.0)", "Accept": "text/html,application/xhtml+xml"}
SECURITY = {"User-Agent": "papasecurity/1.0 (home server audit)", "Content-Type": "application/json"}


class Trouble(Exception):
    """kind: down, blocked, limit or changed; the text is for whoever repairs it."""
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind = kind


# ---------------------------------------------------------------- asking
def get(url, headers=None, data=None, most=4_000_000, timeout=25):
    req = urllib.request.Request(url, headers=headers or {}, data=json.dumps(data).encode() if data is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body, head = r.read(most), r.headers
    except urllib.error.HTTPError as e:
        kind = "limit" if e.code == 429 or (e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0") else \
            "blocked" if e.code in (401, 403, 451) else "down" if e.code >= 500 else "changed"
        raise Trouble(kind, f"HTTP {e.code}") from None
    except (OSError, urllib.error.URLError) as e:
        raise Trouble("down", str(getattr(e, "reason", e))[:200]) from None
    if head.get("x-blocked"):
        raise Trouble("blocked", head["x-blocked"][:200])
    return body, head


def get_json(url, headers=None, data=None):
    body, _ = get(url, headers, data)
    try:
        return json.loads(body)
    except ValueError:
        raise Trouble("changed", "the answer is not JSON") from None


def expect(ok, what):
    if not ok:
        raise Trouble("changed", f"the answer has no {what}")


def map_tiles():
    seen = set()
    for x in (2, 4, 8):  # three places that can't look alike
        body, head = get(f"https://tile.openstreetmap.org/4/{x}/6.png", {"User-Agent": BROWSER, "Referer": f"http://{socket.gethostname()}/"})
        expect(head.get_content_type() == "image/png" and body[:4] == b"\x89PNG", "picture")
        seen.add(body)
    if len(seen) == 1:
        raise Trouble("blocked", "every map picture is the same one")


def place_search():
    d = get_json("https://nominatim.openstreetmap.org/search?format=json&limit=1&q=Paris%2C%20France", {"User-Agent": "home-dashboard/1.0"})
    expect(isinstance(d, list) and d and abs(float(d[0].get("lat", 0)) - 48.85) < .5, "place")


def joke():
    expect(get_json("https://deviens-marrant.fr/api/widget/v1/vanne-du-jour", {"User-Agent": "node"}).get("amorce"), "joke")


def recipe_page():
    body, _ = get("https://www.marmiton.org/recettes/recette_gratin-dauphinois_13809.aspx", RECIPES)
    text = body.decode("utf-8", "replace")
    expect("recipeIngredient" in text and "recipeInstructions" in text, "recipe in the form the import reads")


def mealdb():
    d = get_json("https://www.themealdb.com/api/json/v1/1/lookup.php?i=52772", {"User-Agent": "node"})
    expect((d.get("meals") or [{}])[0].get("strMeal"), "recipe")


def commons():
    url = "https://commons.wikimedia.org/w/api.php?action=query&format=json&formatversion=2&generator=search&gsrsearch=gratin%20filetype:bitmap&gsrnamespace=6&gsrlimit=2&prop=imageinfo&iiprop=url&iiurlwidth=320"
    for i in range(3):
        d = get_json(url, RECIPES)
        if d.get("error", {}).get("code") is None:
            break
        time.sleep(3 * (i + 1))  # "Search is currently too busy" passes quickly; the app waits too
    if d.get("error"):
        raise Trouble("limit" if any(w in d["error"].get("code", "") for w in ("busy", "ratelimit", "lag")) else "changed", str(d["error"].get("info"))[:200])
    pages = d.get("query", {}).get("pages") or [{}]
    thumb = (pages[0].get("imageinfo") or [{}])[0].get("thumburl")
    expect(thumb, "photo")
    expect(get(thumb, RECIPES)[1].get_content_maintype() == "image", "picture")


def video():
    home, trouble = os.path.join(HOME, "paparecipes"), None
    for v in ("dQw4w9WgXcQ", "9bZkp7q19f0"):  # two known ones: a single video can be taken away
        try:
            r = subprocess.run([f"{home}/tools/venv/bin/python", "-I", f"{home}/lib/import/video.py"], capture_output=True, text=True, timeout=120, cwd=home,
                               input=json.dumps({"do": "about", "url": f"https://www.youtube.com/watch?v={v}"}) + "\n")
        except subprocess.TimeoutExpired:
            trouble = trouble or Trouble("down", "no answer in two minutes")
            continue
        try:
            d = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
        except ValueError:
            d = {}
        if d.get("done"):
            return
        why = (r.stderr.strip().splitlines() or [d.get("error") or "no answer"])[-1][:200]
        trouble = trouble or Trouble({"vbusy": "limit", "vlogin": "blocked", "nosite": "down"}.get(d.get("error"), "changed"), why)
    raise trouble


def osv():
    d = get_json("https://api.osv.dev/v1/query", SECURITY, {"package": {"name": "jinja2", "ecosystem": "PyPI"}, "version": "2.4.1"})
    expect(d.get("vulns"), "known problems for a version that has some")


def kev():
    expect(len(get_json("https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json", SECURITY).get("vulnerabilities") or []) > 500, "list")


def endoflife():
    d = get_json("https://endoflife.date/api/ubuntu.json", SECURITY)
    expect(isinstance(d, list) and d and d[0].get("cycle"), "versions")


def github():
    expect(get_json("https://api.github.com/repos/tailscale/tailscale/releases/latest", SECURITY).get("tag_name"), "version")


def semgrep():
    body, _ = get("https://semgrep.dev/c/p/javascript", {"User-Agent": "papasecurity", "Accept": "application/x-yaml"}, most=2000)
    expect(body.lstrip().startswith(b"rules:"), "rules")


def google_drive():
    try:
        r = subprocess.run(["rclone", "about", "gdrive:", "--json", "--retries", "1", "--low-level-retries", "2"], capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise Trouble("down", "no answer in 90 seconds") from None
    if r.returncode:
        why = (r.stderr.strip().splitlines() or ["no answer"])[-1][:200]
        low = why.lower()
        raise Trouble("blocked" if any(w in low for w in ("token", "oauth", "unauthorized", "invalid_grant", "401", "403")) else "down", why)
    free = json.loads(r.stdout).get("free")
    if free is not None and free < 5 * 1024 ** 3:
        raise Trouble("limit", f"only {free / 1024 ** 3:.1f} GB left")


def knkx():
    body, _ = get("https://ondemand.knkx.org/library/shows/749f5e44-6c39-4745-ae10-db50f1941109", {"User-Agent": BROWSER})
    expect(b"<html" in body[:3000].lower(), "page")


# id, app folder, app, what people notice, who is asked, hours between two checks, the check
SERVICES = [
    ("map", "papastuff", "PapaStuff", "The map", "OpenStreetMap", 1, map_tiles),
    ("places", "papastuff", "PapaStuff", "The search for places", "OpenStreetMap", 1, place_search),
    ("joke", "papastuff", "PapaStuff", "The joke of the day", "Deviens Marrant", 1, joke),
    ("web-recipes", "paparecipes", "PapaRecipes", "Importing a recipe from a website", "Marmiton", 6, recipe_page),
    ("mealdb", "paparecipes", "PapaRecipes", "Importing from TheMealDB", "TheMealDB", 1, mealdb),
    ("photos", "paparecipes", "PapaRecipes", "The search for photos", "Wikimedia Commons", 1, commons),
    ("video", "paparecipes", "PapaRecipes", "Importing a video", "YouTube", 24, video),
    ("osv", "papasecurity", "PapaSecurity", "The list of known security problems", "OSV", 1, osv),
    ("kev", "papasecurity", "PapaSecurity", "The list of problems used in attacks", "CISA", 6, kev),
    ("endoflife", "papasecurity", "PapaSecurity", "The dates when support ends", "endoflife.date", 1, endoflife),
    ("github", "papasecurity", "PapaSecurity", "The latest versions of programs", "GitHub", 1, github),
    ("semgrep", "papasecurity", "PapaSecurity", "The rules for checking code", "Semgrep", 6, semgrep),
    ("drive", "papabackup", "PapaBackup", "The copy to Google Drive", "Google Drive", 1, google_drive),
    ("knkx", "papastreams", "PapaStreams", "The link to All Blues", "KNKX", 1, knkx),
]
SAY = {
    "down": "{who} doesn’t answer.",
    "blocked": "{who} refuses our requests.",
    "limit": "{who} says we have reached its limit.",
    "changed": "{who} answers, but not with what the app needs.",
}


def installed(folder):
    return os.path.isdir(os.path.join(HOME, folder))


def ask(service):
    """None when all is well, else (sentence, detail)."""
    _, _, _, _, who, _, check = service
    try:
        check()
        return None
    except Trouble as t:
        return SAY[t.kind].format(who=who), str(t)
    except Exception as e:  # noqa: BLE001 - an answer nobody thought of is trouble too
        return SAY["changed"].format(who=who), f"{type(e).__name__}: {e}"[:200]


# ---------------------------------------------------------------- the real pages
def node():
    return shutil.which("node") or "node"


def pages_installed():
    return os.path.isdir(os.path.join(PAGECHECK, "node_modules"))


def pages_print():
    """The newest change in the files of the apps: another value means that the pages have to be looked at again."""
    newest = 0
    for folder in ("papastuff", "papastreams/server", "papabookmarks", "paparecipes", "papabackup", "papasecurity", "papamonitor", "papalogin"):
        for path, dirs, files in os.walk(os.path.join(HOME, folder)):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "data", "cache", "tools", "models", "state", "test", "pagecheck") and not d.startswith((".", "_"))]
            for f in files:
                if f.endswith((".js", ".cjs", ".css", ".html", ".py")):
                    try:
                        newest = max(newest, int(os.stat(os.path.join(path, f)).st_mtime))
                    except OSError:
                        pass
    return newest


def look_at_pages():
    """[(id, app, what, (sentence, detail) or None)]"""
    try:
        r = subprocess.run([node(), os.path.join(PAGECHECK, "check.js")], capture_output=True, text=True, timeout=420, cwd=PAGECHECK)
        found = json.loads(r.stdout)["pages"]
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, subprocess.TimeoutExpired) else (r.stderr.strip()[-300:] if "r" in locals() else str(e))
        return [("pages", "PapaMonitor", "The daily check of the pages", ("The check itself didn’t work, so nobody is looking at the pages.", why or "no answer"))]
    return [("pages", "PapaMonitor", "The daily check of the pages", None)] + \
        [(f"page-{p['id']}", p["app"], p["what"], (p["problems"][0], "; ".join(p["problems"][1:] + p.get("details", []))[:600]) if p["problems"] else None) for p in found]


def pages_due(state, now):
    p, day = state.get("pages") or {}, time.gmtime(now)
    if not p:
        return True
    start = now - (day.tm_hour * 3600 + day.tm_min * 60 + day.tm_sec) + PAGES_HOUR * 3600
    if start > now:
        start -= 86400
    failing = [c for c in state["checks"].values() if c["kind"] == "page" and not c["ok"]]
    return (p["at"] < start or p.get("print") != pages_print()
            or any(c["fails"] < TELL_AFTER for c in failing)          # once more before somebody gets an email
            or bool(failing) and now - p["at"] >= 6 * 3600 - 600)     # is it back?


# ---------------------------------------------------------------- remembering and telling
def note(state, key, kind, app, what, trouble, now, who=""):
    c = state["checks"].setdefault(key, {"fails": 0, "told": False, "since": now})
    if bool(trouble) == c.get("ok", True):
        c["since"] = now
    c.update(kind=kind, app=app, what=what, who=who, ok=not trouble, at=now, fails=c["fails"] + 1 if trouble else 0,
             says=trouble[0] if trouble else "", detail=trouble[1] if trouble else "")
    if not trouble:
        c["last_ok"] = now


def news(state):
    checks = state["checks"].values()
    return [c for c in checks if not c["ok"] and c["fails"] >= TELL_AFTER and not c["told"]], [c for c in checks if c["ok"] and c["told"]]


def settings():
    out = subprocess.run(["bash", "-c", 'source "$1" && printf "%s\\n%s\\n" "${EMAIL_ENABLED:-false}" "${EMAIL_TO:-}"', "-", os.path.join(HERE, "monitor.conf")],
                         capture_output=True, text=True, timeout=10).stdout.splitlines() + ["", ""]
    return out[0] == "true" and out[1], out[1]


def letter(bad, back, host):
    title = f"{bad[0]['what']} in {bad[0]['app']} doesn’t work" if len(bad) == 1 else f"{len(bad)} things don’t work" if bad else \
        f"{back[0]['what']} in {back[0]['app']} works again" if len(back) == 1 else f"{len(back)} things work again"
    when = lambda t: time.strftime("%d %B, %H:%M UTC", time.gmtime(t))  # noqa: E731
    text = []
    for c in bad:
        text += [f"{c['what']} in {c['app']} doesn’t work, since {when(c['since'])}.", c["says"]] + ([f"Detail: {c['detail']}"] if c["detail"] else []) + [""]
    if bad and back:
        text += ["Works again:"]
    text += [f"{c['what']} in {c['app']} works again." for c in back] + ([""] if back else [])
    if bad:
        text += ["You get one more email when it is back. Nothing was restarted."]
    return f"[{host}] {title}", "\n".join(text + [f"All results: http://{host}:8088/"]) + "\n"


def mailer():
    """msmtp; with sudo where only root may read its settings (they hold the password of the mail account)."""
    if os.environ.get("OUTSIDE_MAIL"):
        return [os.environ["OUTSIDE_MAIL"]]
    own = [os.path.join(HOME, ".msmtprc"), os.path.join(HOME, ".config/msmtp/config"), "/etc/msmtprc"]
    return ["msmtp"] if any(os.access(f, os.R_OK) for f in own) or not os.path.exists("/etc/msmtprc") else ["sudo", "-n", "msmtp"]


def tell(state):
    bad, back = news(state)
    if not bad and not back:
        return
    on, to = settings()
    if on:
        m = EmailMessage()
        m["Subject"], text = letter(bad, back, socket.gethostname())
        m["To"] = to
        m.set_content(text)
        r = subprocess.run([*mailer(), "--", *[a for a in to.split(",") if a]], input=m.as_bytes(), capture_output=True, timeout=60)
        if r.returncode:
            print("The email could not be sent, the next round tries again:", r.stderr.decode(errors="replace").strip()[-300:], file=sys.stderr)
            return
        print("Email sent:", m["Subject"])
    for c in bad:
        c["told"] = True
    for c in back:
        c["told"] = False


def load():
    try:
        with open(STATE) as f:
            s = json.load(f)
        return s if isinstance(s.get("checks"), dict) else {"checks": {}}
    except (OSError, ValueError, AttributeError):
        return {"checks": {}}


def save(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f, indent=1)
    os.replace(STATE + ".tmp", STATE)


def round_(state, now=None, services=None, pages=True):
    now = int(now or time.time())
    here = [s for s in (SERVICES if services is None else services) if installed(s[1])]
    old = state["checks"]
    due = [s for s in here if s[0] not in old or not old[s[0]]["ok"] or now - old[s[0]]["at"] >= s[5] * 3600 - 600]
    with ThreadPoolExecutor(max_workers=6) as pool:
        answers = list(pool.map(ask, due))
    # When nothing at all answers, it is our own internet: that is no news about each service.
    state["internet"] = not (len(due) >= 4 and all(a and "doesn’t answer" in a[0] for a in answers))
    if state["internet"]:
        for s, a in zip(due, answers):
            note(state, s[0], "service", s[2], s[3], a, now, s[4])
    keep = {s[0] for s in here}
    if pages and pages_installed():
        if state["internet"] and pages_due(state, now):
            stamp, found = pages_print(), look_at_pages()
            state["checks"] = {k: c for k, c in state["checks"].items() if c["kind"] != "page" or k in {f[0] for f in found} or len(found) == 1}
            for key, app, what, trouble in found:
                note(state, key, "page", app, what, trouble, now)
            state["pages"] = {"at": now, "print": stamp}
        keep |= {k for k, c in state["checks"].items() if c["kind"] == "page"}
    state["checks"] = {k: c for k, c in state["checks"].items() if k in keep}
    state["at"] = now
    return state


def main():
    if "--now" in sys.argv or "--pages" in sys.argv:
        here = [s for s in SERVICES if installed(s[1])]
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = [(s[2], s[3], a) for s, a in zip(here, pool.map(ask, here))]
        if "--pages" in sys.argv:
            rows += [(app, what, a) for _, app, what, a in look_at_pages()]
        for app, what, a in rows:
            print(f"{'ok  ' if not a else 'FAIL'} {app}: {what}{'' if not a else f' - {a[0]} ({a[1]})'}")
        return 1 if any(a for _, _, a in rows) else 0
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("Another round is still running.")
            return 0
        state = round_(load())
        save(state)   # before the email, so a hanging mail server loses nothing
        tell(state)
        save(state)
    bad = [f"{c['what']} in {c['app']}: {c['says']}" for c in state["checks"].values() if not c["ok"]]
    print("No internet, nothing was judged" if not state["internet"] else f"{len(state['checks'])} checks, " + ("all well" if not bad else "; ".join(bad)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
