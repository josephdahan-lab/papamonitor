"""PapaLogin client for Python apps (Flask or plain http.server). One file, standard library only.

The same file is copied into every project; change it only in papalogin/client and run papalogin/deploy/sync-clients.sh.

    papa = PapaAuth('papabackup', version='3.2', manage=[('POST', '/api/config')])
    papa.flask(app)                       # Flask: then flask.g.papa = {'user', 'name', 'level'}
    who = papa.handler(self)              # http.server: first line of do_GET / do_POST; None = already answered

Settings: ~/.config/papalogin/<app>.json, written by "node cli.js add-app" in papalogin. Without that file the
app answers nobody (PAPA_LOGIN=off in the environment turns the login off on purpose).
"""
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = '1.1.0'
HOUR, DAY = 3600, 86400
FRESH, STALE = 60, 15 * 60      # seconds: how long a confirmed session is trusted before asking again
OFFLINE = 7 * DAY               # how long sessions stay good when PapaLogin does not answer
VISIT = 30 * 60                 # a new visit is counted after this pause
RANK = {'none': 0, 'view': 1, 'use': 2, 'manage': 3}
NETS = [ipaddress.ip_network(n) for n in ('127.0.0.0/8', '::1/128', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
                                          '169.254.0.0/16', '100.64.0.0/10', 'fc00::/7', 'fe80::/10')]


_file = open  # `open` is also the name of an option below


def _now():
    return int(time.time())


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def _mac(key, purpose, body):
    return _b64(hmac.new(key.encode(), f'{purpose}.{body}'.encode(), hashlib.sha256).digest())


def sign(key, purpose, obj):
    body = _b64(json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode())
    return f'{body}.{_mac(key, purpose, body)}'


def verify(key, purpose, text):
    parts = str(text or '').split('.')
    if len(parts) != 2 or not all(parts):
        return None
    if not hmac.compare_digest(parts[1].encode(), _mac(key, purpose, parts[0]).encode()):
        return None
    try:
        obj = json.loads(_unb64(parts[0]))
    except ValueError:
        return None
    if not isinstance(obj, dict) or (obj.get('e') and obj['e'] < _now() - 60):
        return None
    return obj


def _totp_step(secret, given, last):
    given = re.sub(r'\s', '', str(given or ''))
    if not re.fullmatch(r'[0-9]{6}', given):
        return 0
    key, step = base64.b32decode(secret), _now() // 30
    for s in (step - 1, step, step + 1):
        h = hmac.new(key, s.to_bytes(8, 'big'), hashlib.sha1).digest()
        o = h[19] & 15
        code = f'{(int.from_bytes(h[o:o + 4], "big") & 0x7fffffff) % 1000000:06d}'
        if s > last and hmac.compare_digest(code, given):
            return s
    return 0


def _page(title, inner):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
            f'initial-scale=1"><title>{html.escape(title)}</title><style>{STYLE}</style></head><body><main>'
            f'<h1>{html.escape(title)}</h1>{inner}</main></body></html>').encode()


def _local(p):
    return p if re.fullmatch(r'/(?![/\\])[^\\\r\n]*|/', str(p or '')) else '/'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open


def _plain(path):
    """/API//Tiles/ and /api/tiles are the same page for some web servers, so "manage" is looked up in both spellings."""
    path = re.sub(r'[\\/]+', '/', urllib.parse.unquote(path).lower())
    return path.rstrip('/') or '/'


class Request:
    """What the login needs to know about a request, whatever the web server is."""

    def __init__(self, method, target, headers, peer, read):
        # not urlsplit: it reads //api/x as a server called "api", while the app would serve it
        path, _, query = re.sub(r'^[A-Za-z]+://[^/?#]*', '', target).partition('#')[0].partition('?')
        self.method, self.target, self.headers, self.read = method, target, headers, read
        self.path, self.query = path or '/', dict(urllib.parse.parse_qsl(query))
        self.host = headers.get('Host') or ''
        self.hostname = re.sub(r':\d+$', '', self.host)
        peer = (peer or '').removeprefix('::ffff:')
        near = peer in ('127.0.0.1', '::1')
        fwd = headers.get('X-Forwarded-For')
        self.ip = fwd.split(',')[-1].strip() if near and fwd else peer
        self.scheme = 'https' if near and headers.get('X-Forwarded-Proto') == 'https' else 'http'
        self.cookies = {}
        for part in (headers.get('Cookie') or '').split(';'):
            k, eq, v = part.partition('=')
            if eq:
                self.cookies[k.strip()] = v.strip()
        self.safe = method in ('GET', 'HEAD', 'OPTIONS')
        self.set_cookies = []
        self.feature = None
        self.papa = None

    def cookie(self, name, value, age):
        self.set_cookies.append(f'{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={age}'
                                + ('; Secure' if self.scheme == 'https' else ''))


class PapaAuth:
    def __init__(self, app, version=None, open=(), view=(), manage=(), features=(), services=(), token=None, own_health=False, clicks=()):
        self.app, self.app_version = app, version
        self.rules = {'open': open, 'view': view, 'manage': manage, 'services': services}
        self.features, self.token, self.own_health, self.clicks = features, token, own_health, clicks
        base = os.environ.get('PAPA_LOGIN_DIR') or os.path.expanduser('~/.config/papalogin')
        self.cfg, path = None, os.path.join(base, f'{app}.json')
        if os.environ.get('PAPA_LOGIN') == 'off':
            self.mode = 'off'
        else:
            try:
                with _file(path) as f:
                    self.cfg = json.load(f)
                self.cfg['key'], self.cfg['url']
                self.mode = self.cfg.get('login') or 'all'
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.cfg, self.mode = None, 'broken'
                print(f'PapaLogin: {path}: {type(e).__name__}. Nobody can log in until this is fixed '
                      f'(papalogin/cli.js add-app {app}).', file=sys.stderr, flush=True)
        self.id = self.cfg['app'] if self.cfg else app
        self.cookie = 'papa_' + re.sub(r'[^a-z0-9]', '_', app)
        self.emergency_file = os.path.join(base, 'emergency.json')
        self.emergency_log = os.path.join(os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state'), 'papalogin-emergency.log')
        self.seen, self.used, self.visits, self.fails = {}, {}, {}, {}
        self.counts, self.totals, self.events = {}, {}, []
        self.up, self.up_at, self.last_step = True, 0, 0
        self.lock = threading.RLock()
        if self.cfg:
            threading.Thread(target=self._loop, daemon=True, name='papalogin').start()

    # ---- talking to PapaLogin
    def _call(self, what, msg, wait=2.5):
        q = secrets.token_urlsafe(18)
        req = urllib.request.Request(f"{self.cfg['url']}/papa/api/{what}", method='POST',
                                     data=sign(self.cfg['key'], what, {**msg, 'q': q, 't': _now()}).encode(),
                                     headers={'X-Papa-App': self.id, 'Content-Type': 'text/plain'})
        try:
            with _open(req, timeout=wait) as r:
                a = verify(self.cfg['key'], f'{what}-answer', r.read(1 << 20).decode())
            self.up, self.up_at = True, time.time()
            return a if a and a.get('q') == q else {'ok': False}
        except urllib.error.HTTPError as e:
            self.up, self.up_at = True, time.time()
            return None if e.code >= 500 else {'ok': False}
        except (OSError, ValueError):
            self.up, self.up_at = False, time.time()
            return None

    def _reachable(self):
        if time.time() - self.up_at > (5 if self.up else 1):
            try:
                with _open(f"{self.cfg['url']}/papa/api/health", timeout=1.5) as r:
                    self.up = r.status == 200
            except (OSError, ValueError):
                self.up = False
            self.up_at = time.time()
        return self.up

    def _ask(self, sid, host):
        a = self._call('check', {'s': sid, 'h': host})
        with self.lock:
            if a:
                self.seen[sid] = {'at': _now(), 'ok': a.get('ok'), 'u': a.get('u'), 'n': a.get('n'), 'l': a.get('l'), 'ad': a.get('ad'), 'apps': a.get('apps')}
            elif sid in self.seen:
                self.seen[sid]['at'] = _now() - STALE - 1 + 30  # no answer: try again in 30 seconds
                self.seen[sid]['busy'] = False
        return a

    def _person(self, r):
        s = verify(self.cfg['key'], 'session', r.cookies.get(self.cookie))
        if not s or s.get('a') != self.id:
            return None
        if s.get('k') == 'emergency' and not s.get('s'):
            return {'user': 'emergency', 'name': 'Emergency administrator', 'level': 'manage', 'emergency': True}
        sid, k = s['s'], self.seen.get(s['s'])
        age = _now() - k['at'] if k else float('inf')
        if age > STALE:
            a = self._ask(sid, r.hostname)
            if not a:
                if _now() - s['c'] < OFFLINE:
                    return {'user': s['u'], 'name': s['n'], 'level': s['l'], 'offline': True, 'apps': (k or {}).get('apps')}
                return None
            k = self.seen[sid]
            if a.get('ok') and _now() - s['c'] > HOUR:
                s.update(u=a['u'], n=a['n'], l=a['l'], c=_now(), e=_now() + 180 * DAY)
                r.cookie(self.cookie, sign(self.cfg['key'], 'session', s), 180 * DAY)
        elif age > FRESH and not k.get('busy'):
            k['busy'] = True
            threading.Thread(target=self._ask, args=(sid, r.hostname), daemon=True).start()
        return {'user': k['u'], 'name': k['n'], 'level': k['l'], 'admin': bool(k.get('ad')), 'apps': k.get('apps')} if k['ok'] else None

    # ---- counting: only names of features and numbers, sent every minute
    def count(self, user, feature, n=1):
        if self.cfg and user:
            key = (user, feature, _now() // 3600 * 3600)
            with self.lock:
                if len(self.counts) < 5000 or key in self.counts:
                    self.counts[key] = self.counts.get(key, 0) + n

    def total(self, user, name, value):
        if self.cfg and user:
            with self.lock:
                self.totals[(user, name)] = value

    def send(self):
        with self.lock:
            if not (self.counts or self.totals or self.events):
                return
            c, t, ev = self.counts, self.totals, self.events
            self.counts, self.totals, self.events = {}, {}, []
        a = self._call('usage', {'items': [{'u': u, 'f': f, 't': at, 'n': n} for (u, f, at), n in list(c.items())[:2000]],
                                 'totals': [{'u': u, 'k': k, 'v': v} for (u, k), v in t.items()], 'events': ev}, 5)
        if not a:  # keep it for the next time
            with self.lock:
                for k, n in c.items():
                    if len(self.counts) < 5000:
                        self.counts[k] = self.counts.get(k, 0) + n
                self.totals = {**t, **self.totals}
                self.events = (ev + self.events)[-100:]

    def _loop(self):
        while True:
            time.sleep(float(os.environ.get('PAPA_SEND_MS') or 60000) / 1000)
            try:
                self.send()
                t = _now()
                with self.lock:
                    self.seen = {k: v for k, v in self.seen.items() if t - v['at'] < DAY}
                    self.used = {k: v for k, v in self.used.items() if v > t}
                    self.visits = {k: v for k, v in self.visits.items() if t - v < VISIT}
                    self.fails = {k: v for k, v in self.fails.items() if t - v[-1] < 900}
            except Exception as e:  # counting must never stop the app
                print(f'PapaLogin: {type(e).__name__}: {e}', file=sys.stderr, flush=True)

    # ---- answers: (status, headers, body)
    @staticmethod
    def _reply(status, body=b'', kind='text/html; charset=utf-8', **headers):
        body = body if isinstance(body, bytes) else body.encode()
        return status, {'Content-Type': kind, 'Cache-Control': 'no-store', **{k.replace('_', '-'): v for k, v in headers.items()}}, body

    def _json(self, status, obj, **headers):
        return self._reply(status, json.dumps(obj), 'application/json', **headers)

    def _login_url(self, r):
        u = urllib.parse.urlsplit(self.cfg['url'])
        host = r.hostname if r.hostname in (self.cfg.get('same_host') or []) else u.hostname
        return f'{u.scheme}://{host}' + (f':{u.port}' if u.port else '')

    def _start(self, r, nxt):
        nxt = _local(nxt)
        if not self._reachable():
            host = html.escape(urllib.parse.urlsplit(self.cfg['url']).hostname or '')
            more = ('<p><a href="/papa-login/emergency">Emergency login for the administrator</a></p>'
                    if os.path.exists(self.emergency_file) else '')
            return self._reply(503, _page('The login service doesn’t answer',
                               f'<p>PapaLogin on {host} can’t be reached. People who are already logged in can go on.</p>'
                               f'<p><a class="b" href="{html.escape(nxt)}">Try again</a></p>{more}'), Retry_After='30')
        state = secrets.token_urlsafe(18)
        r.cookie(f'papa_go_{state[:8]}', f'{state}.{_b64(nxt.encode())}', 900)
        q = urllib.parse.urlencode({'app': self.id, 'to': f'{r.scheme}://{r.host}', 'state': state})
        return self._reply(302, Location=f'{self._login_url(r)}/papa/go?{q}')

    def _note(self, kind, r):
        e = {'kind': kind, 't': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'from': r.ip, 'agent': (r.headers.get('User-Agent') or '')[:160]}
        with self.lock:
            self.events.append(e)
        print(f'PapaLogin: {kind} login from {r.ip}', file=sys.stderr, flush=True)
        try:
            os.makedirs(os.path.dirname(self.emergency_log), exist_ok=True)
            fd = os.open(self.emergency_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(f"{e['t']} {self.app} {kind} {e['from']} {json.dumps(e['agent'])}\n")
        except OSError as x:
            print(f'PapaLogin: the emergency log cannot be written: {x}', file=sys.stderr, flush=True)

    def _emergency(self, r):
        try:
            with _file(self.emergency_file) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            return self._reply(404, _page('No emergency login', '<p>It has not been set up on this server.</p>'))

        def show(status, err=''):
            code = ('<label>Code from the authenticator app<input name="code" autocomplete="one-time-code" autocapitalize="none" '
                    'required></label>' if rec.get('totp') else '')
            return self._reply(status, _page('Emergency login',
                               '<p>For the administrator, when the normal login doesn’t work. It lasts one hour and every use is recorded.</p>'
                               + (f'<p class="bad">{err}</p>' if err else '')
                               + '<form method="post"><label>Emergency password<input type="password" name="password" autocomplete="off" '
                                 f'required autofocus></label>{code}<button>Log in</button></form><p><a href="/">Back</a></p>'))
        if r.method != 'POST':
            return show(200)
        with self.lock:  # one at a time: counted before the slow check, so tries at the same time count too
            recent = {k: [t for t in self.fails.get(k, []) if _now() - t < 900] for k in (r.ip, '*')}
            if len(recent[r.ip]) >= 5 or len(recent['*']) >= 20:
                return show(429, 'Too many tries. Wait 15 minutes.')
            for k, v in recent.items():
                self.fails[k] = v + [_now()]
        f = dict(urllib.parse.parse_qsl(r.read(20000).decode('utf-8', 'replace')))
        import unicodedata
        _, n, rr, p, salt, want = rec['password'].split('$')
        want = _unb64(want)
        got = hashlib.scrypt(unicodedata.normalize('NFKC', f.get('password', '')).encode(), salt=_unb64(salt), n=int(n), r=int(rr),
                             p=int(p), maxmem=256 * int(n) * int(rr), dklen=len(want))
        ok = hmac.compare_digest(got, want)
        if ok and rec.get('totp'):
            with self.lock:
                step = _totp_step(rec['totp'], f.get('code'), self.last_step)
                h = _b64(hashlib.sha256(re.sub(r'[\s-]', '', f.get('code', '')).lower().encode()).digest())
                if step:
                    self.last_step = step
                elif h in rec.get('recovery', []):
                    rec['recovery'].remove(h)
                    fd = os.open(self.emergency_file + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, 'w') as o:
                        json.dump(rec, o, indent=1)
                    os.replace(self.emergency_file + '.tmp', self.emergency_file)
                else:
                    ok = False
        self._note('emergency' if ok else 'emergency-failed', r)
        if not ok:
            return show(401, 'The password or the code is wrong.')
        self.fails.pop(r.ip, None)
        r.cookie(self.cookie, sign(self.cfg['key'], 'session', {'a': self.id, 'k': 'emergency', 'e': _now() + HOUR}), HOUR)
        return self._reply(302, Location='/')

    # ---- pages of the login itself, the same in every app
    def _own(self, r):
        p = r.path
        if p == '/papa-login/bar.js':
            return self._reply(200, BAR_JS, 'text/javascript; charset=utf-8', Cache_Control='max-age=300')
        if p == '/papa-login/bar.css':
            return self._reply(200, BAR_CSS, 'text/css; charset=utf-8', Cache_Control='max-age=300')
        if p == '/papa-login/me':
            u = None if self.mode == 'off' else self._person(r)
            if not u:
                return self._json(200, {'user': None, 'login': self.mode != 'off'})
            return self._json(200, {'user': u['user'], 'name': u['name'], 'level': u['level'], 'admin': bool(u.get('admin')), 'offline': bool(u.get('offline')), 'app': self.id,
                                    'emergency': bool(u.get('emergency')), 'apps': u.get('apps') or [], 'home': f'{self._login_url(r)}/papa/'})
        if self.mode == 'off':
            return self._reply(404, _page('Not found', '<p><a class="b" href="/">Back</a></p>'))
        if p == '/papa-login/used':  # the page says which of its features was used; only names from clicks count
            u = r.method == 'POST' and self._person(r)
            name = urllib.parse.unquote_plus(r.read(500).decode('utf-8', 'replace')).rstrip('=') if u else ''
            if u and name in self.clicks:
                self.count(u['user'], name)
            return self._reply(204, '', 'text/plain')
        if p == '/papa-login/start':
            return self._start(r, r.query.get('next'))
        if p == '/papa-login/return':
            t, state = verify(self.cfg['key'], 'ticket', r.query.get('ticket')), r.query.get('state', '')
            name = 'papa_go_' + re.sub(r'[^\w-]', '', state[:8], flags=re.A)
            st, _, nxt = r.cookies.get(name, '').partition('.')
            with self.lock:
                good = (t and t.get('a') == self.id and t.get('st') == state and hmac.compare_digest(st.encode(), state.encode())
                        and state not in self.used and t.get('o') == f'{r.scheme}://{r.host}')
                if good:
                    self.used[state] = _now() + 300
                    self.seen.pop(t['s'], None)
            if not good:
                return self._reply(400, _page('Start again', '<p>This login was too old or was started elsewhere.</p>'
                                                             '<p><a class="b" href="/">Continue</a></p>'))
            age = HOUR if t.get('k') == 'emergency' else 180 * DAY
            r.cookie(name, '', 0)
            r.cookie(self.cookie, sign(self.cfg['key'], 'session', {'a': self.id, 'k': t.get('k'), 'u': t['u'], 'n': t['n'], 'l': t['l'],
                                                                    's': t['s'], 'c': _now(), 'e': _now() + age}), age)
            try:
                nxt = _unb64(nxt).decode()
            except ValueError:
                nxt = '/'
            return self._reply(302, Location=urllib.parse.quote(_local(nxt), safe="/?&=#%:+,;@!$'()*~[]"))
        if p == '/papa-login/logout':
            if r.method != 'POST':
                return self._reply(405, '', 'text/plain')
            s = verify(self.cfg['key'], 'session', r.cookies.get(self.cookie))
            if s and s.get('s'):
                self.seen.pop(s['s'], None)
                self._call('check', {'s': s['s'], 'logout': True, 'ip': r.ip})
            # The Papa apps on this server share one host name, so all of them forget this browser at once.
            for n in r.cookies:
                if re.fullmatch(r'papa_[\w-]+', n, re.A):
                    r.cookie(n, '', 0)
            return self._reply(303, '', 'text/plain', Location=f'{self._login_url(r)}/papa/bye')
        if p == '/papa-login/emergency':
            return self._emergency(r)
        return self._reply(404, _page('Not found', '<p><a class="b" href="/">Back</a></p>'))

    def _rule(self, name, r, path=None):
        path = path or r.path
        for x in self.rules[name]:
            if isinstance(x, tuple):
                if x[0] not in ('*', r.method):
                    continue
                x = x[1]
            if x.search(path) if isinstance(x, re.Pattern) else x == path:
                return True
        return False

    def guard(self, r):
        """None when the app may go on (r.papa is set), otherwise the answer to send."""
        try:
            near = any(ipaddress.ip_address(r.ip.split('%')[0]) in n for n in NETS)
        except ValueError:
            near = False
        if not near:
            return self._reply(403, 'Only from the home network.', 'text/plain')
        if r.path == '/api/health' and not self.own_health and r.safe:
            return self._json(200, {'ok': True, 'app': self.app, 'version': self.app_version, 'login': self.mode})
        if not r.safe:  # a change must come from the app's own page, not from another website open in the same browser
            origin, site = r.headers.get('Origin'), r.headers.get('Sec-Fetch-Site')
            if (re.sub(r'^https?://', '', origin) != r.host) if origin else (site and site not in ('same-origin', 'none')):
                return self._json(403, {'error': 'refused: not sent by this app'})
        if self.mode == 'off':
            r.papa = {'user': 'local', 'name': 'Local', 'level': 'manage'}
            return self._own(r) if r.path.startswith('/papa-login/') else None
        if self._rule('open', r):
            r.papa = {'user': None, 'level': 'view'}
            return None
        if self.mode == 'broken':
            return self._reply(503, _page('PapaLogin isn’t set up for this app', f'<p>On the server run <code>node cli.js add-app {html.escape(self.app)}'
                                          '</code> in the papalogin folder, then restart this app.</p>'))
        if r.path.startswith('/papa-login/'):
            return self._own(r)
        bearer = r.headers.get('Authorization') or ''
        if bearer.startswith('Papa '):  # another Papa app
            t = verify(self.cfg['key'], 'service', bearer[5:])
            if t and t.get('a') == self.id and self._rule('services', r):
                r.papa = {'user': None, 'service': t.get('f'), 'level': 'view'}
                return None
            return self._json(401, {'error': 'refused'})
        if self.token and self.token(r):
            r.papa = {'user': None, 'service': 'token', 'level': 'use'}
            return None
        who = self._person(r)
        need = 'manage' if self._rule('manage', r) or self._rule('manage', r, _plain(r.path)) else 'view' if r.safe or self._rule('view', r) else 'use'
        page = r.safe and not r.path.startswith('/api/')
        if not who:
            if self.mode == 'changes' and need == 'view':
                r.papa = {'user': None, 'level': 'view'}
                return None
            if page and 'text/html' not in (r.headers.get('Accept') or ''):  # a program that checks whether the app is alive
                return self._reply(302, Location='/papa-login/start?' + urllib.parse.urlencode({'next': _local(r.target)}))
            return self._start(r, r.target) if page else self._json(401, {'error': 'Log in first.', 'login': '/papa-login/start'}, X_Papa_Login='needed')
        if RANK.get(who['level'], 0) < RANK[need]:
            if page:
                return self._reply(403, _page('Not for your role', '<p>Ask the administrator.</p><p><a class="b" href="/">Back</a></p>'))
            return self._json(403, {'error': 'Your role can’t do this.'})
        r.papa = who
        with self.lock:
            new = _now() - self.visits.get(who['user'], 0) > VISIT
            self.visits[who['user']] = _now()
        if new:
            self.count(who['user'], 'Visit')
        for m, x, name in self.features:
            if m in ('*', r.method) and (x.search(r.path) if isinstance(x, re.Pattern) else x == r.path):
                r.feature = name
                break
        return None

    def used_feature(self, r, status):
        if r.feature and status < 400:
            self.count(r.papa['user'], r.feature)

    # ---- adapters
    HEADERS = {'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'SAMEORIGIN', 'Referrer-Policy': 'same-origin'}
    OWN = {'Referrer-Policy': 'same-origin',
           'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'self'"}

    def flask(self, app):
        import flask

        def before():
            q = flask.request
            target = q.full_path if q.query_string else q.path
            r = flask.g.papa_request = Request(q.method, urllib.parse.quote(target, safe="/?&=%:+,;@!$'()*~[]"), q.headers, q.remote_addr,
                                               lambda n: q.get_data(cache=False)[:n] if (q.content_length or 0) <= n else b'')
            answer = self.guard(r)
            flask.g.papa = r.papa
            flask.g.papa_own = bool(answer)
            if answer:
                status, headers, body = answer
                return flask.Response(body, status=status, headers=headers)

        def after(resp):
            r = flask.g.get('papa_request')
            for k, v in self.HEADERS.items():
                resp.headers.setdefault(k, v)
            if flask.g.get('papa_own'):  # the login's own pages: stricter rules of the app would break their style and forms
                resp.headers.update(self.OWN)
            for c in r.set_cookies if r else ():
                resp.headers.add('Set-Cookie', c)
            if r and r.papa:
                self.used_feature(r, resp.status_code)
            return resp
        app.before_request_funcs.setdefault(None, []).insert(0, before)
        app.after_request_funcs.setdefault(None, []).insert(0, after)  # Flask runs the first one last
        return self

    def handler(self, h):
        """For http.server: returns the person, or None when the answer has been sent."""
        def read(n):
            try:
                size = int(h.headers.get('Content-Length') or 0)
            except ValueError:
                size = 0
            return h.rfile.read(size) if 0 < size <= n else b''
        r = Request(h.command, h.path, h.headers, h.client_address[0], read)
        answer = self.guard(r)
        if not answer:
            h.papa_cookies = r.set_cookies  # sent by end_headers of PapaHandler
            self.used_feature(r, 200)
            return r.papa
        status, headers, body = answer
        if h.command not in ('GET', 'HEAD'):
            h.close_connection = True  # the body may not have been read
        h.papa_cookies = r.set_cookies
        h.send_response(status)
        for k, v in headers.items():
            h.send_header(k, v)
        h.send_header('Content-Length', str(len(body)))
        h.end_headers()
        if h.command != 'HEAD':
            h.wfile.write(body)
        return None


class PapaHandler:
    """Mix into a BaseHTTPRequestHandler (first): adds the common headers and the login cookies to every answer."""
    papa_cookies = ()

    def end_headers(self):
        for k, v in PapaAuth.HEADERS.items():
            self.send_header(k, v)
        for c in self.papa_cookies:
            self.send_header('Set-Cookie', c)
        self.papa_cookies = ()
        super().end_headers()


# The same look and the same menu as papa-auth.cjs (copied from there by deploy/sync-clients.sh).
STYLE = r'''body{margin:0;font:16px/1.5 system-ui,sans-serif;background:#f5f7fb;color:#1d2330}main{max-width:420px;margin:8vh auto;padding:20px 22px;background:#fff;border:1px solid #d8dee9;border-radius:14px}h1{font-size:1.4rem;margin:0 0 .4em}label{display:block;margin:12px 0}input{display:block;box-sizing:border-box;width:100%;padding:10px;margin-top:4px;font:inherit;border:1px solid #b6bfcc;border-radius:9px;background:inherit;color:inherit}button,.b{display:inline-block;padding:10px 18px;font:inherit;font-weight:600;border:0;border-radius:9px;background:#4051b5;color:#fff;text-decoration:none;cursor:pointer}.bad{color:#b3261e}@media(prefers-color-scheme:dark){body{background:#0e1116;color:#e6edf3}main{background:#161b22;border-color:#2a313c}a{color:#9db0ff}.b{color:#fff}.bad{color:#ff8a80}}'''
BAR_CSS = r'''.papa-top{position:relative;z-index:2147483000;display:flex;align-items:center;gap:6px;box-sizing:border-box;height:48px;padding:0 12px;background:#1f1639;border-bottom:3px solid;border-image:linear-gradient(90deg,#ffc83d,#ff7a4d,#ff4f8b,#a63df5,#3d7bff,#12c2a9) 1;color:#fff;font:14px/1.3 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;text-align:left}
.papa-top *{all:unset;box-sizing:border-box}
.papa-top .papa-logo{display:flex;align-items:center;gap:8px;padding:4px 6px;border-radius:8px;font-weight:700;cursor:pointer}.papa-top .papa-logo img{display:block;width:28px;height:30px}
.papa-top .papa-i{display:flex;align-items:center;gap:7px;height:34px;padding:0 10px;border-radius:9px;color:#fff;white-space:nowrap;cursor:pointer}.papa-top .papa-i:hover,.papa-top .papa-logo:hover{background:rgba(255,255,255,.14)}
.papa-top .papa-me{background:rgba(255,255,255,.12);padding-left:5px;border-radius:17px}.papa-top .papa-face{display:block;width:26px;height:26px;border-radius:50%;background:linear-gradient(135deg,#ffc83d,#ff4f8b);color:#2c1550;font-weight:800;line-height:26px;text-align:center}.papa-top .papa-name{max-width:16ch;overflow:hidden;text-overflow:ellipsis}
.papa-top .papa-in{background:#fff;color:#1f1639;font-weight:700}.papa-top .papa-in:hover{background:#ffe9a8}.papa-top .papa-out{border:1px solid rgba(255,255,255,.4)}
.papa-top .papa-gap{flex:1}.papa-top .papa-w{position:relative;display:block}
.papa-top .papa-menu{position:absolute;top:42px;right:0;display:block;width:230px;max-height:min(70vh,560px);overflow:auto;padding:8px;border:1px solid #4b3d78;border-radius:14px;background:#1f1639;box-shadow:0 14px 40px rgba(0,0,0,.45)}.papa-top .papa-left{right:auto;left:0}
.papa-top .papa-menu .papa-i{display:flex;width:100%;height:38px}.papa-top .papa-menu .papa-i[aria-current]{background:rgba(255,255,255,.14);font-weight:700}.papa-top .papa-note{display:block;padding:4px 10px 8px;color:#c9c0e6;white-space:normal}.papa-top .papa-line{display:block;height:1px;margin:6px 4px;background:#4b3d78}
.papa-top :focus-visible{outline:3px solid #ffc83d;outline-offset:1px}.papa-top [hidden]{display:none}
@media (max-width:760px){.papa-top{padding:0 8px;gap:4px}.papa-top .papa-wide{display:none}}
@media (max-width:430px){.papa-top .papa-name{max-width:8ch}.papa-top .papa-i{padding:0 8px}.papa-top .papa-me{padding-left:4px}}
.papa-gone{position:fixed;left:50%;bottom:16px;transform:translateX(-50%);z-index:2147483001;padding:10px 16px;border-radius:12px;background:#1f1639;color:#fff;font:15px/1.4 system-ui,sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.4)}.papa-gone a{color:#ffc83d;font-weight:700;margin-left:10px}
@media screen{.papa-top~body{height:auto;min-height:calc(100vh - 48px)}}
@media print{.papa-top,.papa-gone{display:none}}'''
BAR_JS = r'''(()=>{'use strict';if(window.papaBar)return;window.papaBar=true;
const el=(t,p,...k)=>{const e=document.createElement(t);Object.assign(e,p);e.append(...k.filter(x=>x!=null));return e};
const LOGO='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 210"><linearGradient id="t" x2="1" y2="1"><stop stop-color="#ffc233"/><stop offset=".48" stop-color="#ff6b5e"/><stop offset="1" stop-color="#8a3df5"/></linearGradient><rect x="6" y="11" width="188" height="188" rx="56" fill="url(#t)"/><g fill="#fff"><path fill-rule="evenodd" d="M70 41h41a37 37 0 0 1 0 74H83v45a11.500 11.500 0 0 1-23 0V51a10 10 0 0 1 10-10zm13 23v28h27a14 14 0 0 0 0-28z"/><rect x="72" y="128" width="34" height="14" rx="6"/><rect x="72" y="152" width="44" height="14" rx="6"/></g></svg>');
document.head.append(el('link',{rel:'stylesheet',href:'/papa-login/bar.css?v=2'}));
// The bar stands before the page itself (not in it), so it never covers a header and no layout of the app can move it.
const bar=el('div',{className:'papa-top'});bar.setAttribute('role','navigation');bar.setAttribute('aria-label','Papa apps and account');
const place=()=>{if(!bar.isConnected)document.documentElement.insertBefore(bar,document.body)};
const here=()=>'/papa-login/start?next='+encodeURIComponent(location.pathname+location.search+location.hash);
const real=window.fetch;let gone=false,open=null;
const logo=(href,title)=>el('a',{className:'papa-logo',href,title},el('img',{src:LOGO,alt:''}),el('span',{className:'papa-wide'},'Papa apps'));
const link=(href,text,cls)=>el('a',{className:'papa-i '+(cls||''),href},text);
const close=()=>{if(open){open.menu.hidden=true;open.b.setAttribute('aria-expanded','false');open=null}};
function drop(b,menu){const w=el('div',{className:'papa-w'},b,menu);b.type='button';menu.hidden=true;b.setAttribute('aria-expanded','false');b.setAttribute('aria-haspopup','true');
 b.onclick=()=>{const was=open&&open.b===b;close();if(!was){menu.hidden=false;b.setAttribute('aria-expanded','true');open={b,menu}}};return w}
function loggedOut(){close();bar.replaceChildren(logo('/','Start page'),el('span',{className:'papa-gap'}),link(here(),'Log in','papa-in'));place()}
function out(){if(gone)return;gone=true;loggedOut();document.body.append(el('div',{className:'papa-gone',role:'alert'},'You are logged out.',el('a',{href:here()},'Log in')))}
function leave(m){real('/papa-login/logout',{method:'POST',redirect:'manual'}).finally(()=>{location.href=m.emergency?'/':m.home+'bye'})}
const quit=(m,cls)=>{const b=el('button',{type:'button',className:'papa-i '+cls,title:'Logs you out of all Papa apps on this device'},'Log out');b.onclick=()=>leave(m);return b};
function loggedIn(m){
 const admin=m.admin?[link(m.home+'admin/activity','Statistics'),link(m.home+'admin/people','People'),link(m.home+'admin/roles','Roles')]:[];
 const apps=m.apps.map(a=>{const l=link(a.url,a.name);if(a.id===m.app)l.setAttribute('aria-current','page');return l});
 const me=el('button',{className:'papa-i papa-me',title:'Your profile'},el('span',{className:'papa-face'},(m.name||'?').trim().charAt(0).toUpperCase()),el('span',{className:'papa-name'},m.name||m.user),'▾');me.setAttribute('aria-label','Profile of '+(m.name||m.user));
 const menu=el('div',{className:'papa-menu'},el('span',{className:'papa-note'},m.offline?'The login service doesn’t answer. You can go on.':m.emergency?'Emergency login, for one hour':'User name: '+m.user),m.emergency?null:link(m.home+'profile','My profile'),...admin,el('span',{className:'papa-line'}),quit(m,''));
 bar.replaceChildren(logo(m.home,'All your Papa apps'),...(apps.length?[drop(el('button',{className:'papa-i'},'Apps ▾'),el('div',{className:'papa-menu papa-left'},...apps))]:[]),el('span',{className:'papa-gap'}),
  ...(m.admin?[link(m.home+'admin/activity','Statistics','papa-wide'),link(m.home+'admin/people','People','papa-wide')]:[]),drop(me,menu),quit(m,'papa-out'));place()}
document.addEventListener('click',e=>{if(open&&!bar.contains(e.target))close()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&open){const b=open.b;close();b.focus()}});
window.fetch=async(...a)=>{const r=await real(...a);if(r.status===401&&r.headers.get('X-Papa-Login'))out();return r};
window.papaUsed=n=>{real('/papa-login/used',{method:'POST',body:new URLSearchParams([[n,'']])}).catch(()=>{})};
real('/papa-login/me').then(r=>r.json()).then(m=>{window.papaUser=m;document.dispatchEvent(new CustomEvent('papa-user',{detail:m}));if(m.user)loggedIn({...m,apps:m.apps||[]});else if(m.login)loggedOut()}).catch(()=>{})})();'''
