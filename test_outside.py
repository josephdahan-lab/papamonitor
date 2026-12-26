"""python3 -m unittest test_outside - no network, no real email: services and mail are made up."""
import json, os, stat, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
import outside as o

NOW = 1798200000


def service(key, trouble=None, hours=1):
    def check():
        if trouble:
            raise trouble
    return (key, "", "App", f"Thing {key}", f"Who {key}", hours, check)


class Rounds(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.addCleanup(self.dir.cleanup)
        self.box = os.path.join(self.dir.name, "mail"); self.program = os.path.join(self.dir.name, "send"); self.mail_works(True)
        for p in (mock.patch.dict(os.environ, {"OUTSIDE_MAIL": self.program}), mock.patch.object(o, "settings", lambda: ("me@example.com", "me@example.com"))):
            p.start(); self.addCleanup(p.stop)
        self.state, self.now = {"checks": {}}, NOW

    def mail_works(self, yes):
        with open(self.program, "w") as f:
            f.write(f"#!/bin/sh\n" + (f"cat >> {self.box}; echo ==== >> {self.box}\n" if yes else "cat >/dev/null; exit 1\n"))
        os.chmod(self.program, stat.S_IRWXU)

    def mails(self):
        from email import message_from_string, policy
        try:
            with open(self.box) as f:
                return [message_from_string(x.lstrip(), policy=policy.default) for x in f.read().split("====\n") if x.strip()]
        except FileNotFoundError:
            return []

    def go(self, *services, hours=1):
        self.now += hours * 3600
        self.state = json.loads(json.dumps(o.round_(self.state, self.now, list(services), pages=False)))
        o.tell(self.state)

    def test_two_failures_one_email_and_one_when_it_is_back(self):
        good, bad = service("a"), service("a", o.Trouble("blocked", "HTTP 403"))
        self.go(good); self.go(bad); self.assertEqual(self.mails(), [])
        self.go(good); self.go(bad); self.assertEqual(self.mails(), [], "once is not twice in a row")
        self.go(bad); self.assertEqual(len(self.mails()), 1)
        m = self.mails()[0]; self.assertIn("Thing a in App doesn’t work", m["Subject"]); self.assertIn("Who a refuses our requests.", m.get_content())
        for _ in range(5): self.go(bad)
        self.assertEqual(len(self.mails()), 1, "no email every hour")
        self.go(good); self.go(good); self.assertEqual(len(self.mails()), 2); self.assertIn("works again", self.mails()[1]["Subject"])

    def test_an_email_that_fails_is_sent_later(self):
        bad = service("a", o.Trouble("down", "x")); self.mail_works(False); self.go(bad); self.go(bad); self.go(bad); self.assertEqual(self.mails(), [])
        self.mail_works(True); self.go(bad); self.assertEqual(len(self.mails()), 1)

    def test_our_own_internet_is_no_news_about_the_services(self):
        bad = [service(k, o.Trouble("down", "x")) for k in "abcd"]
        self.go(*[service(k) for k in "abcd"]); self.go(*bad); self.go(*bad); self.go(*bad)
        self.assertFalse(self.state["internet"]); self.assertTrue(all(c["ok"] for c in self.state["checks"].values())); self.assertEqual(self.mails(), [])

    def test_slow_ones_are_asked_less_often_but_again_soon_after_a_failure(self):
        asked = []
        def make(fail):
            def check():
                asked.append(self.now)
                if fail: raise ValueError("odd")
            return ("v", "", "App", "Video", "Site", 24, check)
        self.go(make(False)); [self.go(make(False)) for _ in range(22)]; self.assertEqual(len(asked), 1)
        self.go(make(True), hours=2); self.go(make(True)); self.assertEqual(len(asked), 3); self.assertEqual(len(self.mails()), 1, "an unexpected error counts too")

    def test_one_that_is_gone_is_forgotten(self):
        self.go(service("a"), service("b")); self.go(service("a")); self.assertEqual(list(self.state["checks"]), ["a"])

    def test_pages(self):
        found = [("page-x", "App", "The page", ("The map stays empty.", "d"))]
        with mock.patch.object(o, "pages_installed", lambda: True), mock.patch.object(o, "pages_print", lambda: self.stamp), mock.patch.object(o, "look_at_pages", lambda: self.looks.append(1) or found):
            self.stamp, self.looks = 1, []
            go = lambda t: (o.round_(self.state, t, [], True), o.tell(self.state))
            day = NOW - NOW % 86400 + 12 * 3600
            go(day); go(day + 3600); self.assertEqual((len(self.looks), len(self.mails())), (2, 1), "looked at again after an hour, then told")
            go(day + 7200); self.assertEqual(len(self.looks), 2)
            found[0] = ("page-x", "App", "The page", None); self.stamp = 2; go(day + 10800); self.assertEqual((len(self.looks), len(self.mails())), (3, 2), "a changed app is looked at soon")
            go(day + 14400); self.assertEqual(len(self.looks), 3); go(day + 23 * 3600); self.assertEqual(len(self.looks), 4, "and once a day"); go(day + 24 * 3600); self.assertEqual(len(self.looks), 4)


class Answers(unittest.TestCase):
    def test_kinds_of_trouble(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                code = int(self.path[1:4]); self.send_response(code)
                if self.path.endswith("notice"): self.send_header("x-blocked", "Access denied")
                self.end_headers(); self.wfile.write(b"hello")
        s = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start(); self.addCleanup(s.server_close); self.addCleanup(s.shutdown)
        for path, kind in (("403", "blocked"), ("429", "limit"), ("503", "down"), ("404", "changed"), ("200notice", "blocked")):
            with self.assertRaises(o.Trouble) as t: o.get(f"http://127.0.0.1:{s.server_port}/{path}")
            self.assertEqual(t.exception.kind, kind, path)
        with self.assertRaises(o.Trouble) as t: o.get_json(f"http://127.0.0.1:{s.server_port}/200")
        self.assertEqual(t.exception.kind, "changed")
        with self.assertRaises(o.Trouble) as t: o.get("http://127.0.0.1:1/")
        self.assertEqual(t.exception.kind, "down")

    def test_the_same_picture_everywhere_is_a_notice(self):
        class Head(dict):
            def get_content_type(self): return "image/png"
        with mock.patch.object(o, "get", lambda *a: (b"\x89PNG same", Head())):
            with self.assertRaises(o.Trouble) as t: o.map_tiles()
        self.assertEqual(t.exception.kind, "blocked")


if __name__ == "__main__":
    unittest.main()
