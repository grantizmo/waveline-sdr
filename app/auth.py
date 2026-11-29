"""Single-account login: a session cookie guards every page, API call and the WebSocket.

The account lives in /data/auth.json (salted PBKDF2 hash). First start creates admin / admin and the UI keeps
nagging until it is changed."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

from config import DATA_DIR

AUTH_FILE = DATA_DIR / "auth.json"
COOKIE = "wl_session"
SESSION_DAYS = 30
ITER = 200_000
# reachable without logging in
PUBLIC = {"/login", "/login.html", "/api/login", "/style.css", "/favicon.ico"}


def _hash(pw, salt, it=ITER):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), it).hex()


class Auth:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}  # token -> expiry
        self.fails = {}  # ip -> [count, first_fail_time]
        self._load()

    # ------------------------------------------------------------ account
    def _load(self):
        try:
            self.acct = json.loads(AUTH_FILE.read_text())
            self.sessions = {k: v for k, v in self.acct.get("sessions", {}).items() if v > time.time()}
        except (OSError, ValueError):
            self.acct = None
        if not self.acct or "hash" not in self.acct:
            salt = secrets.token_hex(16)
            self.acct = {"user": "admin", "salt": salt, "hash": _hash("admin", salt), "iter": ITER, "default": True}
            self._save()

    def _save(self):
        d = dict(self.acct, sessions=self.sessions)
        tmp = AUTH_FILE.with_suffix(".tmp")
        try:
            AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(d))
            os.chmod(tmp, 0o600)
            tmp.replace(AUTH_FILE)
        except OSError:
            pass

    def check_password(self, user, pw):
        a = self.acct
        ok_user = hmac.compare_digest(str(user or ""), a["user"])
        ok_pw = hmac.compare_digest(_hash(str(pw or ""), a["salt"], a.get("iter", ITER)), a["hash"])
        return ok_user and ok_pw

    def change(self, current, user, new):
        if not self.check_password(self.acct["user"], current):
            raise ValueError("Current password is wrong")
        user = str(user or "").strip() or self.acct["user"]
        if len(user) > 64:
            raise ValueError("Username is too long")
        new = str(new or "")
        if new and len(new) < 6:
            raise ValueError("Use at least 6 characters for the new password")
        with self.lock:
            self.acct["user"] = user
            if new:
                salt = secrets.token_hex(16)
                self.acct.update(salt=salt, hash=_hash(new, salt), iter=ITER, default=False)
            self._save()

    def info(self):
        return {"user": self.acct["user"], "default": bool(self.acct.get("default"))}

    # ------------------------------------------------------------ login throttling
    def blocked(self, ip):
        f = self.fails.get(ip)
        if not f:
            return 0
        if time.time() - f[1] > 300:
            self.fails.pop(ip, None)
            return 0
        return max(0, int(300 - (time.time() - f[1]))) if f[0] >= 8 else 0

    def failed(self, ip):
        f = self.fails.setdefault(ip, [0, time.time()])
        f[0] += 1

    def succeeded(self, ip):
        self.fails.pop(ip, None)

    # ------------------------------------------------------------ sessions
    def new_session(self):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self.sessions = {k: v for k, v in self.sessions.items() if v > now}
            self.sessions[tok] = now + SESSION_DAYS * 86400
            self._save()
        return tok

    def end_session(self, tok):
        with self.lock:
            if self.sessions.pop(tok, None):
                self._save()

    def end_all(self, keep=None):
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if k == keep}
            self._save()

    def valid(self, tok):
        exp = self.sessions.get(tok or "")
        return bool(exp and exp > time.time())


def cookie_from_scope(scope):
    for k, v in scope.get("headers", []):
        if k == b"cookie":
            c = SimpleCookie()
            try:
                c.load(v.decode("latin-1"))
            except Exception:
                return None
            m = c.get(COOKIE)
            return m.value if m else None
    return None


def _header(scope, name):
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return None


class AuthMiddleware:
    """ASGI middleware: lets public paths through, everything else needs a valid session cookie.
    WebSockets also have to come from this site's own pages (Origin must match Host)."""

    def __init__(self, app, auth):
        self.app, self.auth = app, auth

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if scope["type"] == "http" and path in PUBLIC:
            return await self.app(scope, receive, send)
        ok = self.auth.valid(cookie_from_scope(scope))
        if scope["type"] == "websocket":
            origin, host = _header(scope, b"origin"), _header(scope, b"host")
            if origin and host and urlsplit(origin).netloc != host:
                ok = False
            if not ok:
                await send({"type": "websocket.close", "code": 4401})
                return
            return await self.app(scope, receive, send)
        if ok:
            return await self.app(scope, receive, send)
        if path.startswith("/api/"):
            body = b'{"detail":"login required"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await send({"type": "http.response.start", "status": 303,
                    "headers": [(b"location", b"/login"), (b"content-length", b"0"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": b""})
