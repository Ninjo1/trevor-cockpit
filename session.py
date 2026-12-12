"""Signed session cookies for the on-page sign-in. Standard library only.

A token is "v1.<expiry>.<nonce>.<mac>". The MAC is HMAC-SHA256 over the
first three parts, keyed by a random secret kept in $DATA_DIR and by the
configured password. Changing the password, or deleting the secret file,
signs every device out.
"""
import base64
import hashlib
import hmac
import os
import secrets
import threading
import time

COOKIE = "cockpit_session"
MAX_AGE = 30 * 24 * 3600
SECRET_FILE = ".session_secret"

_lock = threading.Lock()
_cache = {}


def _secret(data_dir):
    path = os.path.join(data_dir, SECRET_FILE)
    with _lock:
        if path in _cache:
            return _cache[path]
        try:
            with open(path, "rb") as handle:
                value = handle.read().strip()
        except OSError:
            value = b""
        if len(value) < 32:
            value = secrets.token_hex(32).encode("ascii")
            os.makedirs(data_dir, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(value)
        _cache[path] = value
        return value


def _key(cfg):
    fingerprint = cfg.password_sha256 or hashlib.sha256((cfg.password or "").encode("utf-8")).hexdigest()
    return hmac.new(_secret(cfg.data_dir), ("key:" + cfg.user + ":" + fingerprint).encode("utf-8"), hashlib.sha256).digest()


def _mac(cfg, body):
    raw = hmac.new(_key(cfg), body.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def issue(cfg, now=None):
    expiry = int(now if now is not None else time.time()) + MAX_AGE
    body = f"v1.{expiry}.{secrets.token_urlsafe(12)}"
    return body + "." + _mac(cfg, body)


def valid(cfg, token, now=None):
    if not cfg.configured() or not isinstance(token, str) or token.count(".") != 3:
        return False
    body, _sep, mac = token.rpartition(".")
    version, expiry, _nonce = body.split(".")
    if version != "v1" or not expiry.isdigit():
        return False
    try:
        expected = _mac(cfg, body)
    except (OSError, UnicodeEncodeError):
        return False
    if not hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii", "replace")):
        return False
    return int(expiry) > int(now if now is not None else time.time())


def from_cookie_header(header):
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == COOKIE:
            return value.strip()
    return ""


def set_cookie(token, secure):
    flags = f"{COOKIE}={token}; Path=/; Max-Age={MAX_AGE}; HttpOnly; SameSite=Lax"
    return flags + ("; Secure" if secure else "")


def clear_cookie(secure):
    flags = f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
    return flags + ("; Secure" if secure else "")


class Throttle:
    """At most `limit` failed sign-ins per client in `window` seconds."""

    def __init__(self, limit=8, window=900):
        self.limit = limit
        self.window = window
        self.lock = threading.Lock()
        self.fails = {}

    def _recent(self, client, now):
        return [t for t in self.fails.get(client, []) if now - t < self.window]

    def blocked(self, client, now=None):
        now = now if now is not None else time.time()
        with self.lock:
            recent = self._recent(client, now)
            self.fails[client] = recent
            return len(recent) >= self.limit

    def fail(self, client, now=None):
        now = now if now is not None else time.time()
        with self.lock:
            recent = self._recent(client, now)
            recent.append(now)
            self.fails[client] = recent
            if len(self.fails) > 5000:
                self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < self.window}

    def clear(self, client):
        with self.lock:
            self.fails.pop(client, None)
