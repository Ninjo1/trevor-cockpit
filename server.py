#!/usr/bin/env python3
"""Cockpit web server. Standard library only. Binds to $PORT.

Auth: an on-page sign-in at /login sets a signed session cookie. HTTP Basic
still works for scripts that send it. Every path except /healthz, /login and
the home-screen icons needs one of the two. Fails closed when neither
BASIC_AUTH_PASS nor BASIC_AUTH_PASS_SHA256 is set. When the hash is set,
it is the password check (SHA-256 hex of the UTF-8 password) and
BASIC_AUTH_PASS is optional. POST /api/ingest uses Authorization: Bearer
$INGEST_TOKEN. GET /api/state, /api/done-sync, and /api/nudge-queue accept
that bearer or the same Basic check. POST /api/nudge only queues a draft
request. This process does not send mail.

Ticks live in $DATA_DIR/state.json. Ingest leaves them in place unless the
payload includes done_ids, undone_ids, or done_ack.
"""
import datetime as dt
import json
import os
import re
from urllib.parse import parse_qs, quote, unquote, urlsplit

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import commands
import decisions
import done_sync
import events
import fxrates
import health
import nudge
import render
from dates import pacific_today
import session
import voice
import watches
import weather as weather_mod
from actions import AREAS, FILTER_AREAS, apply, brief_log, check_id
from shape import prepare_payload
from auth import basic_ok, bearer_ok, origin_allowed
from html import escape
from icons import MANIFEST, icon_png
from store import Config, StateError, data_dir_writable, last_ingest, load_data, load_disk_data, load_state, record_ingest, save_data, save_state
from validate import validate_data

ROOT = os.path.dirname(os.path.abspath(__file__))
CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; connect-src 'self' https://www.bankofcanada.ca; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
)
JSON_LIMIT = 100_000
INGEST_LIMIT = 5_000_000
FORM_LIMIT = 100_000


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Cockpit sign-in</title>
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>body{margin:0;background:#07090d;color:#e8eef6;font:18px/1.45 -apple-system,system-ui,sans-serif}
main{max-width:26rem;margin:12vh auto;padding:24px}label{display:block;margin:14px 0 4px}
input{width:100%;box-sizing:border-box;padding:12px;font:inherit;border-radius:8px;border:1px solid #2a3442;background:#0e131a;color:inherit}
button{margin-top:20px;width:100%;padding:12px;font:inherit;font-weight:600;border:0;border-radius:8px;background:#5fe0ff;color:#07090d}
p.err{color:#ff8a8a}</style></head>
<body><main><h1>Cockpit</h1>__MESSAGE__
<form method="post" action="/login" autocomplete="on">
<input type="hidden" name="next" value="__NEXT__">
<label for="username">User name</label>
<input id="username" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required value="__USER__">
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign in</button></form></main></body></html>"""


def safe_next(value):
    """Only same-site paths. Anything else goes to the board."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ch in value for ch in "\r\n"):
        return "/"
    return value


def make_handler(config):
    import threading

    lock = threading.Lock()
    throttle = session.Throttle()

    class Handler(BaseHTTPRequestHandler):
        cfg = config
        state_lock = lock
        login_throttle = throttle
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _path(self):
            return urlsplit(self.path).path or "/"

        def _area(self):
            query = parse_qs(urlsplit(self.path).query)
            area = (query.get("area") or [""])[0]
            return area if area in AREAS or area in FILTER_AREAS else "All"

        def _send(self, code, body, content_type="text/html; charset=utf-8", extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Content-Security-Policy", CSP)
            for key, value in extra or ():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)

        def _json(self, code, obj, extra=None):
            self._send(code, json.dumps(obj), "application/json; charset=utf-8", extra)

        def _read(self, limit):
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                return b"", None
            try:
                length = int(raw_length)
            except ValueError:
                return None, "bad length"
            if length < 0 or length > limit:
                return None, "too large"
            return self.rfile.read(length), None

        def _unconfigured(self):
            self._json(503, {"ok": False, "error": "BASIC_AUTH_PASS is unset"})

        def _unauthorized(self, scheme="Basic"):
            if scheme == "Bearer":
                extra = [("WWW-Authenticate", 'Bearer realm="Cockpit"')]
                body = "Authentication required"
            else:
                # No Basic challenge, so a browser never shows its pop-up box.
                extra = []
                body = "Authentication required. Sign in at /login."
            self._send(401, body, "text/plain; charset=utf-8", extra)

        def _session_ok(self):
            token = session.from_cookie_header(self.headers.get("Cookie"))
            return bool(token) and session.valid(self.cfg, token)

        def _basic_ok(self):
            """True for a valid session cookie or a valid Basic header."""
            if self._session_ok():
                return True
            return basic_ok(
                self.headers.get("Authorization"),
                self.cfg.user,
                self.cfg.password,
                self.cfg.password_sha256,
            )

        def _secure(self):
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            return proto == "https"

        def _client(self):
            # Render appends the real client address last. Earlier entries can be forged.
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            return forwarded or (self.client_address[0] if self.client_address else "")

        def _redirect(self, location, extra=None):
            headers = [("Location", location)] + list(extra or ())
            self._send(303, "", "text/plain; charset=utf-8", headers)

        def _login_page(self, code=200, message="", next_path="/", user=""):
            note = f'<p class="err" role="alert">{escape(message)}</p>' if message else ""
            page = (
                LOGIN_PAGE.replace("__MESSAGE__", note)
                .replace("__NEXT__", escape(safe_next(next_path), quote=True))
                .replace("__USER__", escape(user, quote=True))
            )
            self._send(code, page)

        def _login_get(self):
            next_path = safe_next((parse_qs(urlsplit(self.path).query).get("next") or ["/"])[0])
            if self._basic_ok():
                self._redirect(next_path)
                return
            self._login_page(next_path=next_path)

        def _login_post(self):
            if not self._same_origin():
                return
            body, error = self._read(FORM_LIMIT)
            if error:
                self._send(413 if error == "too large" else 400, "Could not read the form.", "text/plain; charset=utf-8")
                return
            fields = {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}
            user = fields.get("username", "")
            password = fields.get("password", "")
            next_path = safe_next(fields.get("next", "/"))
            client = self._client()
            if self.login_throttle.blocked(client):
                print("sign-in blocked: too many failed tries", flush=True)
                self._login_page(429, "Too many tries. Wait 15 minutes and try again.", next_path, user)
                return
            import base64

            header = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            if not basic_ok(header, self.cfg.user, self.cfg.password, self.cfg.password_sha256):
                self.login_throttle.fail(client)
                print("sign-in failed", flush=True)
                self._login_page(401, "That user name and password did not match.", next_path, user)
                return
            self.login_throttle.clear(client)
            token = session.issue(self.cfg)
            print("sign-in ok", flush=True)
            self._redirect(next_path, [("Set-Cookie", session.set_cookie(token, self._secure()))])

        def _basic(self):
            if self._basic_ok():
                return True
            self._unauthorized("Basic")
            return False

        def _same_origin(self):
            if origin_allowed(
                self.headers.get("Origin"),
                self.headers.get("X-Forwarded-Host") or self.headers.get("Host"),
                self.headers.get("X-Forwarded-Proto"),
                self.headers.get("Sec-Fetch-Site"),
            ):
                return True
            self._json(403, {"ok": False, "error": "origin is not allowed"})
            return False

        def _health(self):
            if not self.cfg.configured():
                self._unconfigured()
                return
            if not data_dir_writable(self.cfg):
                self._json(503, {"ok": False, "error": "DATA_DIR is not writable"})
                return
            self._json(200, {"ok": True})

        def _logout(self):
            page = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Signed out</title>
<style>body{margin:0;background:#07090d;color:#e8eef6;font:18px/1.45 -apple-system,system-ui,sans-serif}
main{max-width:36rem;margin:10vh auto;padding:24px}a{color:#5fe0ff}</style></head>
<body><main><h1>Signed out</h1>
<p>The cockpit is locked on this device.</p>
<p><a href="/login">Sign in again</a></p></main></body></html>"""
            self._send(200, page, extra=[("Set-Cookie", session.clear_cookie(self._secure()))])

        def _rates(self, data):
            fallback = None
            fx = data.get("fx") if isinstance(data, dict) else None
            if isinstance(fx, dict):
                fallback = fx.get("usdcad", fx.get("rate"))
            elif isinstance(fx, (int, float)) and not isinstance(fx, bool):
                fallback = fx
            elif isinstance(data, dict) and isinstance(data.get("fx_usdcad"), (int, float)):
                fallback = data.get("fx_usdcad")
            return fxrates.get_rates(fallback)

        def _forecasts(self, data):
            places = data.get("weather_places") if isinstance(data, dict) else None
            if not isinstance(places, list) or not places:
                return None
            return weather_mod.get_forecasts(places, data_dir=self.cfg.data_dir)

        def _page(self):
            with open(os.path.join(ROOT, "app.html"), encoding="utf-8") as handle:
                template = handle.read()
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    data = load_data(self.cfg)
                forecasts = self._forecasts(data)
                rates = self._rates(data)
                queued = commands.list_commands(self.cfg)
                page = render.fill(
                    template, data, state, area=self._area(), weather=forecasts, rates=rates,
                    last_ingest=last_ingest(self.cfg),
                    commands=queued["items"],
                    bridge=queued["bridge"],
                )
            except StateError as ex:
                self._send(500, f"Could not read ticks: {ex}", "text/plain; charset=utf-8")
                return
            except Exception:
                self._send(500, "Could not build the page.", "text/plain; charset=utf-8")
                return
            self._send(200, page)

        def _state(self):
            header = self.headers.get("Authorization")
            allowed = bearer_ok(header, self.cfg.ingest_token) or self._basic_ok()
            if not allowed:
                self._unauthorized("Bearer" if (header or "").lower().startswith("bearer ") else "Basic")
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(
                200,
                {
                    "ok": True,
                    "todos": state.get("todos") or {},
                    "custom": state.get("custom") or [],
                    "emails": state.get("emails") or {},
                    "updated_at": state.get("updated_at"),
                    "last_ingest": last_ingest(self.cfg),
                    "server_time": now_iso(),
                },
            )

        def _data(self):
            try:
                with self.state_lock:
                    data = load_data(self.cfg)
                    payload = {
                        "data": data,
                        "state": load_state(self.cfg),
                        "server_time": now_iso(),
                        "source_health": health.snapshot(data, last_ingest(self.cfg)),
                    }
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, payload)

        def _fragment(self):
            try:
                with self.state_lock:
                    data = load_data(self.cfg)
                    state = load_state(self.cfg)
                forecasts = self._forecasts(data)
                rates = self._rates(data)
                queued = commands.list_commands(self.cfg)
                main, counts, jarvis = render.render_main(
                    data, state, self._area(), weather=forecasts, rates=rates, last_ingest=last_ingest(self.cfg),
                    commands=queued["items"], bridge=queued["bridge"],
                )
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"main": main, "counts": counts, "jarvis": jarvis})

        def _ingest(self):
            if not self.cfg.ingest_token:
                self._json(503, {"ok": False, "error": "INGEST_TOKEN is unset"})
                return
            if not bearer_ok(self.headers.get("Authorization"), self.cfg.ingest_token):
                self._unauthorized("Bearer")
                return
            body, error = self._read(INGEST_LIMIT)
            if error == "too large":
                self._json(413, {"ok": False, "error": "body is too large"})
                return
            if error:
                self._json(400, {"ok": False, "error": "body length is not valid"})
                return
            try:
                obj = json.loads(body.decode("utf-8") or "null")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            try:
                validate_data(obj)
                done_sync.validate_payload(obj)
                prepare_payload(obj)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            sync_counts = {"done_ids": 0, "undone_ids": 0, "done_ack": 0}
            try:
                with self.state_lock:
                    previous = load_disk_data(self.cfg)
                    health.preserve_last_good(previous, obj)
                    save_data(self.cfg, obj)
                    needs_watches = isinstance(obj.get("watches"), list)
                    needs_sync = done_sync.touches(obj)
                    if needs_watches or needs_sync:
                        state = load_state(self.cfg)
                        if needs_watches:
                            watches.apply_payload(state, obj["watches"])
                        if needs_sync:
                            sync_counts = done_sync.apply_ingest(state, obj, now_iso())
                        if needs_watches or sync_counts.get("changed"):
                            save_state(self.cfg, state)
            except OSError:
                self._json(500, {"ok": False, "error": "could not store data"})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            try:
                record = record_ingest(self.cfg, now_iso(), obj)
                print(f"ingest ok at {record['at']} items={record['items']} generated_at={record['generated_at']}", flush=True)
            except OSError:
                print("ingest ok, but the ingest record could not be written", flush=True)
            restaurants = obj.get("restaurants") or {}
            self._json(
                200,
                {
                    "ok": True,
                    "items": len(obj.get("items") or []),
                    "calendar": len(obj.get("calendar") or []),
                    "restaurants": len(restaurants.get("eat") or []) + len(restaurants.get("delivery") or []),
                    "done_ids": sync_counts.get("done_ids", 0),
                    "undone_ids": sync_counts.get("undone_ids", 0),
                    "done_ack": sync_counts.get("done_ack", 0),
                },
            )

        def _sync_auth(self):
            header = self.headers.get("Authorization")
            allowed = bearer_ok(header, self.cfg.ingest_token) or self._basic_ok()
            if not allowed:
                self._unauthorized("Bearer" if (header or "").lower().startswith("bearer ") else "Basic")
                return False
            return True

        def _done_sync_list(self):
            if not self._sync_auth():
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "pending": done_sync.list_pending(state), "server_time": now_iso()})

        def _done_sync_ack(self):
            if not self._sync_auth():
                return
            body, error = self._read(JSON_LIMIT)
            if error == "too large":
                self._json(413, {"ok": False, "error": "body is too large"})
                return
            if error:
                self._json(400, {"ok": False, "error": "body length is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "null")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            try:
                entries = done_sync.acks_from_body(payload)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    acked = done_sync.ack(state, entries)
                    save_state(self.cfg, state)
                    pending = done_sync.list_pending(state)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            except OSError:
                self._json(500, {"ok": False, "error": "could not store ticks"})
                return
            self._json(200, {"ok": True, "acked": acked, "pending": pending})

        def _command_actor(self):
            return self.cfg.user or "owner"

        def _command_queue_result(self, payload):
            try:
                with self.state_lock:
                    item, replay = commands.queue_command(self.cfg, payload, self._command_actor())
            except commands.CommandError as ex:
                return ex.status, str(ex)
            except OSError:
                return 500, "could not store the command"
            return 200, {"item": item, "replay": replay}

        def _command_queue(self, payload):
            status, result = self._command_queue_result(payload)
            if status != 200:
                self._json(status, {"ok": False, "error": result})
                return
            self._json(200, {"ok": True, **result})

        def _command_run_result(self, payload):
            try:
                with self.state_lock:
                    data = load_data(self.cfg)
                    item = commands.run_synthetic(
                        self.cfg,
                        payload.get("request_id"),
                        commands.SYNTHETIC_OWNER,
                        payload.get("version"),
                        data,
                    )
            except commands.CommandError as ex:
                return ex.status, str(ex)
            except OSError:
                return 500, "could not store the command"
            return 200, item

        def _command_run(self, payload):
            status, result = self._command_run_result(payload)
            if status != 200:
                self._json(status, {"ok": False, "error": result})
                return
            self._json(200, {"ok": True, "result": result})

        def _command_review_result(self, payload):
            try:
                with self.state_lock:
                    item = commands.review_command(
                        self.cfg,
                        payload.get("request_id"),
                        self._command_actor(),
                        payload.get("version"),
                        payload.get("verdict"),
                    )
            except commands.CommandError as ex:
                return ex.status, str(ex)
            except OSError:
                return 500, "could not store the command"
            return 200, item

        def _command_review(self, payload):
            status, result = self._command_review_result(payload)
            if status != 200:
                self._json(status, {"ok": False, "error": result})
                return
            self._json(200, {"ok": True, "result": result})

        def _command_list(self):
            if not self._sync_auth():
                return
            try:
                body = commands.list_commands(self.cfg)
            except commands.CommandError as ex:
                self._json(ex.status, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, **body})

        def _command_bridge(self):
            if not self._sync_auth():
                return
            self._json(200, {"ok": True, **commands.BRIDGE})

        def _command_pickup(self):
            if not bearer_ok(self.headers.get("Authorization"), self.cfg.ingest_token):
                self._unauthorized("Bearer")
                return
            try:
                with self.state_lock:
                    nxt = commands.next_queued(self.cfg)
                    if nxt is None:
                        self._json(200, {"ok": True, "item": None, "bridge": commands.BRIDGE})
                        return
                    data = load_data(self.cfg)
                    item = commands.run_synthetic(
                        self.cfg, nxt["request_id"], commands.SYNTHETIC_OWNER, nxt["version"], data
                    )
            except commands.CommandError as ex:
                self._json(ex.status, {"ok": False, "error": str(ex)})
                return
            except OSError:
                self._json(500, {"ok": False, "error": "could not store the command"})
                return
            self._json(200, {"ok": True, "item": item, "bridge": commands.BRIDGE})

        def _nudge_apply(self, payload):
            """Queue a draft nudge. This process does not send mail."""
            if not isinstance(payload, dict):
                return 400, "body must be an object"
            try:
                item_id = check_id(payload.get("id"))
            except ValueError as ex:
                return 400, str(ex)
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    record = nudge.queue(state, item_id, now_iso())
                    save_state(self.cfg, state)
            except StateError as ex:
                return 500, str(ex)
            except OSError:
                return 500, "could not store the nudge"
            return 200, record

        def _nudge_list(self):
            if not self._sync_auth():
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "pending": nudge.list_pending(state), "server_time": now_iso()})

        def _nudge_ack(self):
            if not self._sync_auth():
                return
            body, error = self._read(JSON_LIMIT)
            if error == "too large":
                self._json(413, {"ok": False, "error": "body is too large"})
                return
            if error:
                self._json(400, {"ok": False, "error": "body length is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "null")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            try:
                entries = nudge.acks_from_request(payload)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    acked = nudge.ack(state, entries)
                    save_state(self.cfg, state)
                    pending = nudge.list_pending(state)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            except OSError:
                self._json(500, {"ok": False, "error": "could not store the nudge"})
                return
            self._json(200, {"ok": True, "acked": acked, "pending": pending})

        def _mutate(self, op, body):
            try:
                with self.state_lock:
                    moment = dt.datetime.now(dt.timezone.utc)
                    state = load_state(self.cfg)
                    data = load_data(self.cfg)
                    zone, _label = render.resolve_display()
                    captured = events.capture(data, state, op, body, moment.astimezone(zone).date())
                    result = apply(state, op, body, now_iso())
                    events.record_action(state, op, body, result, captured, moment)
                    state["log"] = list(state.get("log") or [])
                    state["log"].append(brief_log(op, body, now_iso()))
                    save_state(self.cfg, state)
            except KeyError:
                return 404, "unknown op"
            except ValueError as ex:
                return 400, str(ex)
            except StateError as ex:
                return 500, str(ex)
            except OSError:
                return 500, "could not store ticks"
            return 200, result

        def _api_post(self, op):
            if not self._same_origin() or not self._basic():
                return
            body, error = self._read(JSON_LIMIT)
            if error == "too large":
                self._json(413, {"ok": False, "error": "body is too large"})
                return
            if error:
                self._json(400, {"ok": False, "error": "body length is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            if op == "nudge":
                status, result = self._nudge_apply(payload)
                if status != 200:
                    self._json(status, {"ok": False, "error": result})
                    return
                self._json(200, {"ok": True, "result": result})
                return
            if op == "question/toggle":
                payload = self._question_payload(payload)
            if op == "voice/draft_request":
                self._voice_queue(payload)
                return
            if op == "voice/ask":
                self._voice_ask(payload)
                return
            if op == "decisions":
                status, result = self._decision_apply(payload)
                if status != 200:
                    self._json(status, {"ok": False, "error": result})
                    return
                self._json(200, {"ok": True, "result": result})
                return
            if op == "events":
                self._event_write(payload)
                return
            if op == "commands":
                self._command_queue(payload)
                return
            if op == "commands/run":
                self._command_run(payload)
                return
            if op == "commands/review":
                self._command_review(payload)
                return
            status, result = self._mutate(op, payload)
            if status != 200:
                self._json(status, {"ok": False, "error": result})
                return
            self._json(200, {"ok": True, "result": result})

        def _voice_guard(self):
            token = self.cfg.voice_pickup_token
            if not token:
                self._json(503, {"ok": False, "error": "VOICE_PICKUP_TOKEN is unset"})
                return False
            if not bearer_ok(self.headers.get("Authorization"), token):
                self._unauthorized("Bearer")
                return False
            return True

        def _voice_list(self):
            if not self._voice_guard():
                return
            status = (parse_qs(urlsplit(self.path).query).get("status") or ["pending"])[0]
            if status not in ("pending", "done"):
                self._json(400, {"ok": False, "error": "status must be pending or done"})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"requests": voice.list_drafts(state, status)})

        def _voice_done(self, request_id):
            if not self._voice_guard():
                return
            body, error = self._read(JSON_LIMIT)
            if error:
                self._json(413 if error == "too large" else 400, {"ok": False, "error": "body is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            if not isinstance(payload, dict):
                payload = {}
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    record = voice.finish_draft(state, request_id, payload.get("draft_weblink"), now_iso())
                    save_state(self.cfg, state)
            except KeyError:
                self._json(404, {"ok": False, "error": "request was not found"})
                return
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "result": record})

        def _voice_queue(self, payload):
            if not isinstance(payload, dict):
                self._json(400, {"ok": False, "error": "body must be an object"})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    data = load_data(self.cfg)
                    record = voice.queue_draft(state, data, payload.get("item_id"), payload.get("text") or "", now_iso())
                    save_state(self.cfg, state)
            except KeyError:
                self._json(404, {"ok": False, "error": "item was not found"})
                return
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "result": record})

        def _voice_ask(self, payload):
            if not isinstance(payload, dict):
                self._json(400, {"ok": False, "error": "body must be an object"})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    data = load_data(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            zone, _label = render.resolve_display()
            moment = dt.datetime.now(dt.timezone.utc)
            facts = voice.board_facts(
                data, state, moment.astimezone(zone).date(), moment, zone,
                due_today=pacific_today(moment),
            )
            self._json(200, {"ok": True, "answer": voice.answer(payload.get("text") or "", facts)})

        def _decision_apply(self, payload):
            try:
                with self.state_lock:
                    moment = dt.datetime.now(dt.timezone.utc)
                    state = load_state(self.cfg)
                    data = load_data(self.cfg)
                    captured = events.capture_decision(data, state, payload)
                    record = decisions.queue_decision(state, data, payload, now_iso(), moment)
                    events.record_decision(state, payload, record, captured, moment)
                    save_state(self.cfg, state)
            except KeyError:
                return 404, "decision was not found"
            except ValueError as ex:
                return 400, str(ex)
            except StateError as ex:
                return 500, str(ex)
            return 200, record

        def _decision_list(self):
            if not self._voice_guard():
                return
            status = (parse_qs(urlsplit(self.path).query).get("status") or ["queued"])[0]
            if status not in ("queued", "done", "failed"):
                self._json(400, {"ok": False, "error": "status must be queued, done, or failed"})
                return
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"decisions": decisions.list_decisions(state, status)})

        def _decision_result(self, decision_id):
            if not self._voice_guard():
                return
            body, error = self._read(JSON_LIMIT)
            if error:
                self._json(413 if error == "too large" else 400, {"ok": False, "error": "body is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            if not isinstance(payload, dict):
                payload = {}
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    record = decisions.record_result(state, decision_id, payload.get("status"), payload.get("note"), now_iso())
                    save_state(self.cfg, state)
            except KeyError:
                self._json(404, {"ok": False, "error": "decision was not found"})
                return
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "result": record})

        def _event_write(self, payload):
            try:
                with self.state_lock:
                    moment = dt.datetime.now(dt.timezone.utc)
                    state = load_state(self.cfg)
                    record = events.record_client(state, payload, moment)
                    save_state(self.cfg, state)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            except OSError:
                self._json(500, {"ok": False, "error": "could not store the event"})
                return
            self._json(200, {"ok": True, "result": record})

        def _event_list(self):
            if not self._voice_guard():
                return
            query = parse_qs(urlsplit(self.path).query)
            since_text = (query.get("since") or [""])[0].strip()
            limit_text = (query.get("limit") or [""])[0].strip()
            try:
                since = events.parse_time(since_text) if since_text else None
                limit = events.parse_limit(limit_text)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            try:
                with self.state_lock:
                    moment = dt.datetime.now(dt.timezone.utc)
                    state = load_state(self.cfg)
                    page, next_since, changed = events.select(state, since, limit, moment, since_text)
                    if changed:
                        save_state(self.cfg, state)
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"events": page, "next_since": next_since})

        def _watch_update(self, watch_id):
            if not self._voice_guard():
                return
            body, error = self._read(JSON_LIMIT)
            if error:
                self._json(413 if error == "too large" else 400, {"ok": False, "error": "body is not valid"})
                return
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"ok": False, "error": "body is not JSON"})
                return
            if not isinstance(payload, dict):
                payload = {}
            try:
                with self.state_lock:
                    state = load_state(self.cfg)
                    record = watches.update(state, watch_id, payload)
                    save_state(self.cfg, state)
            except ValueError as ex:
                self._json(400, {"ok": False, "error": str(ex)})
                return
            except StateError as ex:
                self._json(500, {"ok": False, "error": str(ex)})
                return
            self._json(200, {"ok": True, "watch": record})

        def _question_payload(self, payload):
            """Stamp the Robbins day from the current-location zone, not the browser."""
            body = dict(payload) if isinstance(payload, dict) else {}
            try:
                data = load_data(self.cfg)
            except Exception:
                data = {}
            day, _zone = render.ritual_day(None, data, dt.datetime.now(dt.timezone.utc))
            body["day"] = day
            return body

        def _form(self, op):
            if not self._same_origin() or not self._basic():
                return
            body, error = self._read(FORM_LIMIT)
            if error:
                self._send(413 if error == "too large" else 400, "Could not read the form.", "text/plain; charset=utf-8")
                return
            fields = {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}
            try:
                if op == "todo/toggle":
                    payload = {"id": fields["id"], "done": fields.get("done") == "1"}
                elif op == "email/handled":
                    payload = {"id": fields["id"], "handled": fields.get("handled") == "1"}
                elif op == "todo/add":
                    payload = {
                        "title": fields.get("title", ""),
                        "area": fields.get("area"),
                        "due": fields.get("due", ""),
                        "notes": fields.get("notes", ""),
                    }
                elif op == "todo/edit":
                    payload = {
                        "id": fields["id"],
                        "title": fields.get("title", ""),
                        "area": fields.get("area"),
                        "due": fields.get("due", ""),
                        "notes": fields.get("notes", ""),
                    }
                elif op == "todo/quadrant":
                    payload = {"id": fields["id"], "quadrant": fields.get("quadrant")}
                elif op == "snooze":
                    payload = {
                        "id": fields["id"],
                        "kind": fields.get("kind") or "todo",
                        "until": fields.get("until", ""),
                        "clear": fields.get("clear") == "1",
                    }
                elif op == "question/toggle":
                    payload = self._question_payload({"id": fields["id"], "done": fields.get("done") == "1"})
                elif op == "nudge":
                    payload = {"id": fields["id"]}
                elif op == "decision":
                    payload = {
                        "type": fields.get("type"),
                        "target": fields.get("target"),
                        "choice": fields.get("choice"),
                        "undo": fields.get("undo") == "1",
                    }
                elif op == "events":
                    payload = {
                        "type": fields.get("type"),
                        "area": fields.get("area") or "",
                        "label": fields.get("label") or "",
                        "kind": fields.get("kind") or "",
                        "place": fields.get("place") or "",
                    }
                elif op == "commands":
                    payload = {
                        "intent": fields.get("intent"),
                        "scope": fields.get("scope") or "board",
                        "target": fields.get("target") or "local",
                        "approval": fields.get("approval") == "1",
                    }
                elif op == "commands/run":
                    payload = {
                        "request_id": fields.get("request_id"),
                        "version": int(fields.get("version") or 0),
                    }
                elif op == "commands/review":
                    payload = {
                        "request_id": fields.get("request_id"),
                        "version": int(fields.get("version") or 0),
                        "verdict": fields.get("verdict"),
                    }
                else:
                    self._send(404, "Not found", "text/plain; charset=utf-8")
                    return
            except KeyError:
                self._send(400, "The form is missing a field.", "text/plain; charset=utf-8")
                return
            if op == "events":
                try:
                    with self.state_lock:
                        moment = dt.datetime.now(dt.timezone.utc)
                        state = load_state(self.cfg)
                        events.record_client(state, payload, moment)
                        save_state(self.cfg, state)
                except ValueError as ex:
                    self._send(400, str(ex), "text/plain; charset=utf-8")
                    return
                except StateError as ex:
                    self._send(500, str(ex), "text/plain; charset=utf-8")
                    return
                self._send(200, "ok", "text/plain; charset=utf-8")
                return
            if op == "nudge":
                status, result = self._nudge_apply(payload)
            elif op == "decision":
                status, result = self._decision_apply(payload)
            elif op == "commands":
                status, result = self._command_queue_result(payload)
            elif op == "commands/run":
                status, result = self._command_run_result(payload)
            elif op == "commands/review":
                status, result = self._command_review_result(payload)
            else:
                status, result = self._mutate(op, payload)
            if status != 200:
                self._send(status, f"Could not save. {result}", "text/plain; charset=utf-8")
                return
            area_q = fields.get("area_q") or ""
            location = "/" + (f"?area={quote(area_q)}" if area_q in AREAS or area_q in FILTER_AREAS else "")
            if op == "question/toggle":
                location += "#principles"
            elif op == "decision":
                location += "#decisions"
            elif fields.get("id"):
                location += "#" + render.dom_id("i", fields["id"])
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_GET(self):
            self._route(write=False)

        def do_HEAD(self):
            self._route(write=False)

        def do_POST(self):
            self._route(write=True)

        def do_PUT(self):
            self._send(405, "Method not allowed", "text/plain; charset=utf-8")

        do_DELETE = do_PUT
        do_PATCH = do_PUT

        def _route(self, write):
            if not self.cfg.configured():
                self._unconfigured()
                return
            path = self._path()
            if not write and path == "/healthz":
                self._health()
                return
            if not write and path == "/logout":
                self._logout()
                return
            if path == "/login":
                if write:
                    self._login_post()
                else:
                    self._login_get()
                return
            if not write and path in ICON_PATHS:
                self._icon(path)
                return
            if not write and path in ("/", "/index.html") and not self._basic_ok():
                if not self.headers.get("Authorization"):
                    self._redirect("/login")
                    return
            if write and path == "/api/ingest":
                self._ingest()
                return
            if not write and path == "/api/state":
                self._state()
                return
            if path == "/api/done-sync":
                if write:
                    self._done_sync_ack()
                else:
                    self._done_sync_list()
                return
            if path == "/api/nudge-queue":
                if write:
                    self._nudge_ack()
                else:
                    self._nudge_list()
                return
            if path == "/api/commands" and not write:
                self._command_list()
                return
            if path == "/api/commands/bridge" and not write:
                self._command_bridge()
                return
            if path == "/api/commands/pickup" and write:
                self._command_pickup()
                return
            if not write and path == "/api/voice/draft_requests":
                self._voice_list()
                return
            done_match = re.fullmatch(r"/api/voice/draft_requests/([^/]+)/done", path)
            if write and done_match:
                self._voice_done(done_match.group(1))
                return
            if not write and path == "/api/decisions":
                self._decision_list()
                return
            if not write and path == "/api/events":
                self._event_list()
                return
            watch_match = re.fullmatch(r"/api/watches/([^/]+)", path)
            if write and watch_match:
                self._watch_update(unquote(watch_match.group(1)))
                return
            result_match = re.fullmatch(r"/api/decisions/([^/]+)/result", path)
            if write and result_match:
                self._decision_result(result_match.group(1))
                return
            if path.startswith("/api/") or path.startswith("/form/") or path in (
                "/",
                "/index.html",
                "/manifest.webmanifest",
                "/apple-touch-icon.png",
                "/icon-192.png",
                "/icon-512.png",
                "/favicon.ico",
            ):
                if not self._basic():
                    return
            else:
                if not self._basic():
                    return
                self._send(404, "Not found", "text/plain; charset=utf-8")
                return
            if write:
                if path.startswith("/api/"):
                    self._api_post(path[len("/api/") :])
                    return
                if path.startswith("/form/"):
                    self._form(path[len("/form/") :])
                    return
                self._send(404, "Not found", "text/plain; charset=utf-8")
                return
            if path in ("/", "/index.html"):
                self._page()
            elif path == "/api/data":
                self._data()
            elif path == "/api/fragment":
                self._fragment()
            elif path == "/manifest.webmanifest":
                self._send(200, MANIFEST, "application/manifest+json; charset=utf-8")
            elif path == "/apple-touch-icon.png":
                self._send(200, icon_png(180), "image/png")
            elif path == "/icon-192.png":
                self._send(200, icon_png(192), "image/png")
            elif path == "/icon-512.png":
                self._send(200, icon_png(512), "image/png")
            elif path == "/favicon.ico":
                self._send(200, icon_png(32), "image/png")
            else:
                self._send(404, "Not found", "text/plain; charset=utf-8")

        def _icon(self, path):
            if path == "/apple-touch-icon.png":
                self._send(200, icon_png(180), "image/png")
            elif path == "/icon-192.png":
                self._send(200, icon_png(192), "image/png")
            elif path == "/icon-512.png":
                self._send(200, icon_png(512), "image/png")
            else:
                self._send(200, icon_png(32), "image/png")

    return Handler


ICON_PATHS = (
    "/apple-touch-icon.png",
    "/icon-192.png",
    "/icon-512.png",
    "/favicon.ico",
)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    config = Config.from_env(ROOT)
    host = os.environ.get("BIND", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    try:
        os.makedirs(config.data_dir, exist_ok=True)
    except OSError as ex:
        print(f"data dir not ready: {ex}", flush=True)
    httpd = Server((host, port), make_handler(config))
    print(f"listening on {host}:{port}", flush=True)
    record = last_ingest(config)
    if record:
        print(f"last data push at {record['at']} generated_at={record.get('generated_at')}", flush=True)
    else:
        print("no data push on record yet", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
