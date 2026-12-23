"""Auth, ingest, tick survival, and atomic writes for the cockpit server."""
import base64
import datetime as dt
import hashlib
import json
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import decisions
import events
import render
import store
import voice
from actions import apply
from auth import basic_ok, bearer_ok, const_eq, origin_allowed
from server import Server, make_handler
from store import Config, atomic_write, fresh_state, save_state
from validate import validate_data

PT = ZoneInfo("America/Vancouver")
SAMPLE = os.path.join(ROOT, "sample", "data.json")
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF]")


def visible(page):
    text = re.sub(r"<script[\s\S]*?</script>", " ", page, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return text


def question_box(html, question):
    """The markup of the checklist row that contains this question text."""
    before, _sep, _after = html.partition(question)
    start = before.rfind("<li")
    return before[start:]


def basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return "Basic " + token


class HttpCase(unittest.TestCase):
    password = "test-pass"
    token = "test-token"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            data_dir=self.tmp.name,
            password=self.password,
            user="trevor",
            ingest_token=self.token,
            sample_path=SAMPLE,
        )
        self.httpd = Server(("127.0.0.1", 0), make_handler(self.cfg))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, path, method="GET", data=None, headers=None, auth=True, follow=True):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if auth is True:
            req.add_header("Authorization", basic("trevor", self.password))
        elif isinstance(auth, str):
            req.add_header("Authorization", auth)
        for key, value in (headers or {}).items():
            req.add_header(key, value)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(urllib.request.HTTPHandler if follow else NoRedirect)
        try:
            with opener.open(req, timeout=5) as res:
                return res.status, {key.lower(): value for key, value in res.headers.items()}, res.read()
        except urllib.error.HTTPError as ex:
            return ex.code, {key.lower(): value for key, value in ex.headers.items()}, ex.read()

    def sample(self):
        return json.load(open(SAMPLE, encoding="utf-8"))


class AuthTests(HttpCase):
    def test_constant_time_compare_ignores_length(self):
        self.assertTrue(const_eq(b"abc", b"abc"))
        self.assertFalse(const_eq(b"short", b"a much longer password value"))
        self.assertFalse(basic_ok("Basic " + base64.b64encode(b"trevor:nope").decode(), "trevor", "test-pass"))
        self.assertFalse(basic_ok(None, "trevor", ""))
        self.assertFalse(bearer_ok("Bearer something", ""))

    def test_fail_closed_when_password_unset(self):
        raw = tempfile.TemporaryDirectory()
        cfg = Config(data_dir=raw.name, password="", user="trevor", ingest_token="tok", sample_path=SAMPLE)
        httpd = Server(("127.0.0.1", 0), make_handler(cfg))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            port = httpd.server_address[1]
            for path in ("/", "/healthz", "/api/state", "/api/ingest"):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET" if path != "/api/ingest" else "POST")
                if path == "/api/ingest":
                    req.data = b"{}"
                    req.add_header("Authorization", "Bearer tok")
                try:
                    with urllib.request.urlopen(req, timeout=5) as res:
                        status, body = res.status, res.read()
                except urllib.error.HTTPError as ex:
                    status, body = ex.code, ex.read()
                self.assertEqual(status, 503, path)
                self.assertIn(b"BASIC_AUTH_PASS is unset", body)
                self.assertNotIn(b"North Pier", body)
        finally:
            httpd.shutdown()
            httpd.server_close()
            raw.cleanup()

    def test_healthz_is_open_only_when_configured(self):
        status, _headers, body = self.request("/healthz", auth=False)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_pages_require_sign_in_without_a_popup(self):
        status, headers, body = self.request("/", auth=False, follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("location"), "/login")
        self.assertNotIn("www-authenticate", headers)
        self.assertNotIn(b"North Pier", body)
        status, headers, body = self.request("/", auth=basic("trevor", "wrong"))
        self.assertEqual(status, 401)
        self.assertNotIn("www-authenticate", headers)
        self.assertNotIn(b"North Pier", body)
        status, _headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"North Pier Cafe", body)
        status, headers, _body = self.request("/api/data", auth=False)
        self.assertEqual(status, 401)
        self.assertNotIn("www-authenticate", headers)

    def login(self, user="trevor", password=None, next_path="/", headers=None):
        form = urllib.parse.urlencode({"username": user, "password": self.password if password is None else password, "next": next_path}).encode()
        return self.request("/login", method="POST", data=form, auth=False, follow=False, headers=headers or {"Content-Type": "application/x-www-form-urlencoded"})

    def test_login_page_sets_a_session_that_opens_the_board(self):
        status, headers, body = self.request("/login", auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'type="password"', body)
        self.assertNotIn(b"North Pier", body)
        status, headers, _body = self.login()
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("location"), "/")
        cookie = headers.get("set-cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        jar = cookie.split(";", 1)[0]
        status, _headers, body = self.request("/", auth=False, headers={"Cookie": jar})
        self.assertEqual(status, 200)
        self.assertIn(b"North Pier Cafe", body)
        status, _headers, body = self.request("/api/state", auth=False, headers={"Cookie": jar})
        self.assertEqual(status, 200)
        status, _headers, body = self.request("/", auth=False, headers={"Cookie": jar[:-3] + "abc"}, follow=False)
        self.assertEqual(status, 303)

    def test_login_rejects_bad_password_and_offsite_next(self):
        status, headers, body = self.login(password="wrong")
        self.assertEqual(status, 401)
        self.assertNotIn("set-cookie", headers)
        self.assertIn(b"did not match", body)
        status, _headers, _body = self.login(user="other")
        self.assertEqual(status, 401)
        status, headers, _body = self.login(next_path="//evil.example/x")
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("location"), "/")
        status, headers, _body = self.login(headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example", "Host": "127.0.0.1"})
        self.assertEqual(status, 403)

    def test_login_throttles_repeated_failures(self):
        for _ in range(8):
            self.login(password="wrong")
        status, _headers, body = self.login()
        self.assertEqual(status, 429)
        self.assertIn(b"Too many tries", body)

    def test_icons_are_open_and_manifest_is_not(self):
        status, _headers, _body = self.request("/apple-touch-icon.png", auth=False)
        self.assertEqual(status, 200)
        status, _headers, _body = self.request("/manifest.webmanifest", auth=False)
        self.assertEqual(status, 401)

    def test_password_change_signs_devices_out(self):
        _status, headers, _body = self.login()
        jar = headers.get("set-cookie", "").split(";", 1)[0]
        self.cfg.password = "changed-pass"
        status, _headers, _body = self.request("/", auth=False, headers={"Cookie": jar}, follow=False)
        self.assertEqual(status, 303)

    def test_logout_clears_the_session(self):
        status, headers, body = self.request("/logout")
        self.assertEqual(status, 200)
        self.assertIn(b"Signed out", body)
        self.assertIn("Max-Age=0", headers.get("set-cookie", ""))
        self.assertNotIn("www-authenticate", headers)

    def test_ingest_is_recorded_for_the_feed_check(self):
        status, _headers, body = self.request("/api/state")
        self.assertEqual(json.loads(body).get("last_ingest"), None)
        payload = json.dumps(self.sample()).encode()
        status, _headers, body = self.request("/api/ingest", method="POST", data=payload, auth=f"Bearer {self.token}", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200, body)
        status, _headers, body = self.request("/api/state")
        record = json.loads(body)["last_ingest"]
        self.assertEqual(record["generated_at"], self.sample()["generated_at"])
        self.assertTrue(record["at"].endswith("Z"))

    def test_sha256_password_check_is_constant_time_and_hash_wins(self):
        digest = hashlib.sha256("hash-secret".encode("utf-8")).hexdigest()
        good = "Basic " + base64.b64encode(b"trevor:hash-secret").decode()
        plain = "Basic " + base64.b64encode(b"trevor:plain-secret").decode()
        wrong_user = "Basic " + base64.b64encode(b"other:hash-secret").decode()
        self.assertTrue(basic_ok(good, "trevor", "", digest))
        self.assertTrue(basic_ok(good, "trevor", "plain-secret", digest.upper()))
        self.assertFalse(basic_ok(plain, "trevor", "plain-secret", digest))
        self.assertFalse(basic_ok(wrong_user, "trevor", "", digest))
        self.assertFalse(basic_ok(None, "trevor", "plain-secret", digest))
        self.assertFalse(basic_ok(good, "trevor", "", "not-a-hash"))
        self.assertTrue(origin_allowed(None, "host", "https"))
        self.assertTrue(origin_allowed("null", "127.0.0.1:8765", None, "same-origin"))
        self.assertFalse(origin_allowed("null", "127.0.0.1:8765", None, "cross-site"))
        self.assertFalse(origin_allowed("https://evil.example", "127.0.0.1:8765", "https"))


def _serve(cfg):
    httpd = Server(("127.0.0.1", 0), make_handler(cfg))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


class HashAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.digest = hashlib.sha256(b"hash-secret").hexdigest()
        self.cfg = Config(
            data_dir=self.tmp.name,
            password="plain-secret",
            user="trevor",
            ingest_token="test-token",
            sample_path=SAMPLE,
            password_sha256=self.digest,
        )
        self.httpd = _serve(self.cfg)
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _open(self, path, auth=None, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        if auth:
            req.add_header("Authorization", auth)
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, res.read()
        except urllib.error.HTTPError as ex:
            return ex.code, ex.read()

    def test_hash_wins_and_state_uses_the_same_check(self):
        status, body = self._open("/healthz")
        self.assertEqual(status, 200, body)
        hashed = "Basic " + base64.b64encode(b"trevor:hash-secret").decode()
        plaintext = "Basic " + base64.b64encode(b"trevor:plain-secret").decode()
        status, body = self._open("/", auth=plaintext)
        self.assertEqual(status, 401, body)
        status, body = self._open("/", auth=hashed)
        self.assertEqual(status, 200, body)
        self.assertIn(b"North Pier Cafe", body)
        status, body = self._open("/api/state", auth=hashed)
        self.assertEqual(status, 200, body)
        self.assertIn("todos", json.loads(body))
        status, body = self._open("/api/state", auth=plaintext)
        self.assertEqual(status, 401, body)
        status, body = self._open("/api/state", auth="Bearer test-token")
        self.assertEqual(status, 200, body)

    def test_hash_alone_is_enough(self):
        self.cfg.password = ""
        status, body = self._open("/healthz")
        self.assertEqual(status, 200, body)
        hashed = "Basic " + base64.b64encode(b"trevor:hash-secret").decode()
        status, body = self._open("/api/state", auth=hashed)
        self.assertEqual(status, 200, body)
        status, _body = self._open("/api/ingest", method="POST")
        self.assertEqual(status, 401)

    def test_from_env_reads_the_hash(self):
        previous = os.environ.get("BASIC_AUTH_PASS_SHA256")
        os.environ["BASIC_AUTH_PASS_SHA256"] = self.digest.upper() + "\n"
        try:
            cfg = Config.from_env()
        finally:
            if previous is None:
                os.environ.pop("BASIC_AUTH_PASS_SHA256", None)
            else:
                os.environ["BASIC_AUTH_PASS_SHA256"] = previous
        self.assertEqual(cfg.password_sha256, self.digest)
        self.assertTrue(cfg.configured())


class IngestTests(HttpCase):
    def _post(self, payload, auth):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return self.request(
            "/api/ingest",
            method="POST",
            data=data,
            auth=auth,
            headers={"Content-Type": "application/json"},
        )

    def test_ingest_auth_and_validation(self):
        good = self.sample()
        status, _headers, _body = self._post(good, auth=False)
        self.assertEqual(status, 401)
        status, _headers, _body = self._post(good, auth=basic("trevor", self.password))
        self.assertEqual(status, 401)
        status, _headers, _body = self._post(good, auth="Bearer wrong-token")
        self.assertEqual(status, 401)
        status, _headers, body = self._post(good, auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["ok"])
        bad = self.sample()
        bad["restaurants"] = {"city": "X"}
        status, _headers, body = self._post(bad, auth="Bearer " + self.token)
        self.assertEqual(status, 400, body)
        stored = json.load(open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8"))
        self.assertEqual(stored["restaurants"]["city"], "Sample Harbor")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "data.json.prev")))
        good["notes"] = ["Second push, still sample."]
        status, _headers, body = self._post(good, auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        previous = json.load(open(os.path.join(self.tmp.name, "data.json.prev"), encoding="utf-8"))
        self.assertEqual(previous["restaurants"]["city"], "Sample Harbor")
        self.assertNotIn("Second push", json.dumps(previous))

    def test_ingest_token_unset_fails_closed(self):
        self.cfg.ingest_token = ""
        status, _headers, body = self._post(self.sample(), auth="Bearer test-token")
        self.assertEqual(status, 503)
        self.assertIn(b"INGEST_TOKEN is unset", body)

    def test_sample_file_validates(self):
        validate_data(self.sample())


class TickTests(HttpCase):
    def test_tick_survives_ingest(self):
        status, _headers, body = self.request(
            "/api/todo/toggle",
            method="POST",
            data=json.dumps({"id": "S-now-1", "done": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _headers, page = self.request("/")
        self.assertIn(b"it done", page)
        pushed = self.sample()
        pushed["items"][0]["done"] = False
        pushed["items"][0]["title"] = "Sample: renamed by the data push"
        status, _headers, body = self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(pushed).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])
        status, _headers, page = self.request("/")
        text = page.decode()
        self.assertIn("it done", text)
        self.assertIn("Sample: renamed by the data push", text)
        status, _headers, body = self.request("/api/state", auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        remote = json.loads(body)
        self.assertTrue(remote["todos"]["S-now-1"]["done"])
        self.assertNotIn("log", remote)

    def test_edit_and_snooze_round_trip(self):
        status, _headers, body = self.request(
            "/api/todo/add",
            method="POST",
            data=json.dumps({"title": "Ship it!", "area": "Personal", "due": "2026-11-01", "notes": "Hello!"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        item_id = json.loads(body)["result"]["id"]
        status, _headers, body = self.request(
            "/api/todo/edit",
            method="POST",
            data=json.dumps({"id": item_id, "title": "Ship the sample", "notes": "Updated note"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _headers, body = self.request(
            "/api/snooze",
            method="POST",
            data=json.dumps({"id": "S-open-1", "kind": "todo", "until": "2099-01-01"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _headers, page = self.request("/")
        text = visible(page.decode())
        self.assertIn("Ship the sample", text)
        self.assertNotIn("!", text)
        self.assertIsNone(EMOJI.search(text))
        self.assertIn("Snoozed", page.decode())

    def test_form_post_marks_done_without_javascript(self):
        status, headers, body = self.request(
            "/form/todo/toggle",
            method="POST",
            data=b"id=S-now-1&done=1&area=",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            follow=False,
        )
        self.assertEqual(status, 303, body)
        self.assertTrue(headers.get("location", "").startswith("/"))
        status, _headers, page = self.request("/")
        self.assertIn(b"it done", page)

    def test_cross_origin_post_is_rejected(self):
        status, _headers, body = self.request(
            "/api/todo/toggle",
            method="POST",
            data=json.dumps({"id": "S-now-1", "done": True}).encode(),
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403, body)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "state.json")))


class AtomicTests(unittest.TestCase):
    def test_failed_write_keeps_the_original_and_no_temp_file(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            path = os.path.join(tmp.name, "state.json")
            store.atomic_write_json(path, {"ok": True})

            def boom(handle):
                handle.write("{")
                raise RuntimeError("disk")

            with self.assertRaises(RuntimeError):
                atomic_write(path, boom)
            self.assertEqual(json.load(open(path, encoding="utf-8")), {"ok": True})
            self.assertFalse(any(name.startswith(".tmp-") for name in os.listdir(tmp.name)))
        finally:
            tmp.cleanup()

    def test_daily_backups_cover_14_days(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = Config(data_dir=tmp.name, password="x", sample_path=None)
            backup = os.path.join(tmp.name, "backups")
            os.makedirs(backup)
            start = dt.date(2026, 10, 1)
            for offset in range(20):
                day = start + dt.timedelta(days=offset)
                with open(os.path.join(backup, f"state-{day.isoformat()}.json"), "w", encoding="utf-8") as handle:
                    handle.write("{}\n")
            moment = dt.datetime(2026, 10, 30, 9, 0, tzinfo=PT)
            save_state(cfg, fresh_state(), now=moment)
            names = set(os.listdir(backup))
            self.assertIn("state-2026-10-30.json", names)
            self.assertNotIn("state-2026-10-16.json", names)
            self.assertIn("state-2026-10-17.json", names)
            kept = []
            for name in names:
                kept.append(dt.date.fromisoformat(name[len("state-") : -len(".json")]))
            cutoff = dt.date(2026, 10, 30) - dt.timedelta(days=13)
            self.assertTrue(all(day >= cutoff for day in kept))
            saved = json.load(open(os.path.join(backup, "state-2026-10-30.json"), encoding="utf-8"))
            self.assertIn("todos", saved)
            self.assertFalse(any(name.startswith(".tmp-") for name in os.listdir(tmp.name)))
        finally:
            tmp.cleanup()

    def test_corrupt_state_is_not_overwritten(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            cfg = Config(data_dir=tmp.name, password="x", sample_path=SAMPLE)
            path = os.path.join(tmp.name, "state.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{")
            state = {"todos": {}, "custom": [], "emails": {}, "log": []}
            with self.assertRaises(store.StateError):
                apply_in_place = store.load_state(cfg)
                apply(apply_in_place, "todo/toggle", {"id": "S-now-1", "done": True}, "2026-10-30T00:00:00Z")
            self.assertEqual(open(path, encoding="utf-8").read(), "{")
        finally:
            tmp.cleanup()


class PageTests(unittest.TestCase):
    def test_render_has_sections_and_flight_clash(self):
        data = json.load(open(SAMPLE, encoding="utf-8"))
        html, _counts, _jarvis = render.render_main(data, fresh_state(), today=dt.date(2026, 10, 30))
        for needle in (
            "North Pier Cafe",
            "Harbor Bowl",
            "Emails waiting",
            "Money owed",
            "Today and the next 7 days",
            "Flight clash",
            "Principles",
            "Join Teams",
            "ClickUp sample",
            "Sample Labs",
            "You owe",
        ):
            self.assertIn(needle, html, needle)
        text = visible(html)
        self.assertNotIn("!", text)
        self.assertIsNone(EMOJI.search(text))
        flight, overlap = render.classify_clashes(data["calendar"])
        self.assertIn("cal-flight", flight)
        self.assertIn("cal-harbor", flight)
        self.assertNotIn("cal-tomorrow", flight)
        self.assertNotIn("cal-tomorrow", overlap)

    def test_template_has_home_screen_hooks(self):
        template = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn('rel="manifest"', template)
        self.assertIn("apple-touch-icon", template)
        self.assertIn("apple-mobile-web-app-capable", template)
        self.assertIn("bankofcanada.ca", template)
        moment = dt.datetime(2026, 10, 30, 18, 0, tzinfo=dt.timezone.utc)
        clocks = render.clocks_html(moment, env={"HOME_TZ": "Asia/Bangkok", "HOME_LABEL": "Bangkok"})
        for city in ("Chicago", "New York", "Netherlands", "Sweden", "Seoul", "Tokyo", "San Diego", "UTC"):
            self.assertNotIn(city, clocks)
        self.assertLess(clocks.find(">Bangkok<"), clocks.find(">Vancouver<"))
        self.assertLess(clocks.find(">Vancouver<"), clocks.find(">Amsterdam<"))
        self.assertIn("clk current", clocks)
        self.assertIn(">Here<", clocks)
        self.assertIn(">Home<", clocks)
        self.assertEqual(clocks.count("data-tz="), 3)
        self.assertIn('data-tz="Asia/Bangkok"', clocks)
        self.assertNotIn("America/Los_Angeles", clocks)
        self.assertNotIn("Clocks show the time this page was built", template)
        self.assertIn("<!--PRE_JARVIS-->", template)
        self.assertLess(template.find("<!--PRE_JARVIS-->"), template.find("<!--PRE_FX-->"))
        self.assertLess(template.find("<!--PRE_FX-->"), template.find('id="clocks"'))
        self.assertIn("credentials: \"same-origin\"", template)
        self.assertIn("location.assign", template)
        self.assertIn("form.submit", template)

    def test_zones_and_display_day(self):
        zone, label = render.resolve_display({})
        self.assertEqual(zone.key, "America/Vancouver")
        self.assertEqual(label, "Vancouver")
        zone, label = render.resolve_display({"HOME_TZ": "Asia/Bangkok"})
        self.assertEqual(zone.key, "Asia/Bangkok")
        self.assertEqual(label, "Bangkok")
        zone, label = render.resolve_display({"HOME_TZ": "Asia/Bangkok", "DISPLAY_TZ": "Europe/Amsterdam"})
        self.assertEqual(zone.key, "Europe/Amsterdam")
        self.assertEqual(label, "Amsterdam")
        zone, label = render.resolve_display({"DISPLAY_TZ": "Not/AZone", "HOME_TZ": "Asia/Bangkok"})
        self.assertEqual(zone.key, "Asia/Bangkok")
        zone, label = render.resolve_display({"DISPLAY_TZ": "Nope", "HOME_TZ": "Also/Nope"})
        self.assertEqual(zone.key, "America/Vancouver")
        home_label, home_key = render.home_clock({"HOME_TZ": "Asia/Bangkok"})
        self.assertEqual((home_label, home_key), ("Bangkok", "Asia/Bangkok"))
        home_label, home_key = render.home_clock({"HOME_TZ": "Asia/Bangkok", "HOME_LABEL": "Where I am"})
        self.assertEqual(home_label, "Where I am")
        home_label, home_key = render.home_clock({"HOME_TZ": "America/Argentina/Buenos_Aires"})
        self.assertEqual(home_label, "Buenos Aires")
        home_rows = render.clock_rows({})
        self.assertEqual([row[0] for row in home_rows], ["White Rock BC", "Vancouver", "Amsterdam"])
        self.assertEqual(
            [row[1] for row in home_rows],
            ["America/Vancouver", "America/Vancouver", "Europe/Amsterdam"],
        )
        self.assertEqual(home_rows[0][2], "Here")
        self.assertEqual(home_rows[1][2], "Home")
        self.assertTrue(home_rows[0][3])
        self.assertNotIn("Bangkok", [row[0] for row in home_rows])
        vancouver_rows = render.clock_rows({"HOME_TZ": "America/Vancouver"})
        self.assertEqual([row[1] for row in vancouver_rows], ["America/Vancouver", "Europe/Amsterdam"])
        self.assertEqual(vancouver_rows[0][2], "Here")
        amsterdam_rows = render.clock_rows({"HOME_TZ": "Europe/Amsterdam", "HOME_LABEL": "Amsterdam"})
        self.assertEqual([row[1] for row in amsterdam_rows], ["Europe/Amsterdam", "America/Vancouver"])
        self.assertEqual(amsterdam_rows[0][2], "Here")
        self.assertEqual(amsterdam_rows[1][2], "Home")
        osaka = {"restaurant_locations": [
            {"name": "Osaka", "from": "2026-11-07", "until": "2026-11-10", "tz": "Asia/Tokyo", "currency": "JPY", "eat": [], "delivery": []},
        ]}
        osaka_rows = render.clock_rows({"HOME_TZ": "Asia/Bangkok"}, osaka, dt.date(2026, 11, 8))
        self.assertEqual(osaka_rows[0][0], "Osaka")
        self.assertEqual(osaka_rows[0][1], "Asia/Tokyo")
        self.assertEqual([row[1] for row in osaka_rows], ["Asia/Tokyo", "America/Vancouver", "Europe/Amsterdam"])
        data = {
            "generated_at": "2026-10-30T17:00:00Z",
            "items": [],
            "calendar": [{
                "id": "z1",
                "subject": "Zone check meeting",
                "allDay": False,
                "start": "2026-10-30T17:00:00Z",
                "end": "2026-10-30T18:00:00Z",
                "stale": False,
            }],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }
        bangkok, _counts, _jarvis = render.render_main(
            data, fresh_state(), today=dt.date(2026, 10, 30),
            zone=ZoneInfo("Asia/Bangkok"), zone_label="Bangkok",
        )
        self.assertIn("Tomorrow, Sat Oct 31", bangkok)
        self.assertIn("12:00 AM", bangkok)
        self.assertNotIn("Pacific", bangkok)
        self.assertIn('id="source-health"', bangkok)
        self.assertIn("America/Vancouver", bangkok)
        self.assertNotIn("Zone check meeting", bangkok.split("Tomorrow, Sat Oct 31")[0])
        vancouver, _counts, _jarvis = render.render_main(
            data, fresh_state(), today=dt.date(2026, 10, 30),
            zone=ZoneInfo("America/Vancouver"), zone_label="Vancouver",
        )
        self.assertIn("10:00 AM", vancouver)
        self.assertIn("Zone check meeting", vancouver.split("Tomorrow, Sat Oct 31")[0])

    def test_repo_has_no_personal_mailboxes(self):
        banned = ("@trevorsmall.com", "@echandia.com", "@fifi4solutions.com", "NGROK_AUTHTOKEN", "store-f2dd5dab")
        for dirpath, dirs, files in os.walk(ROOT):
            dirs[:] = [name for name in dirs if name not in {".git", "__pycache__", "var"}]
            for name in files:
                if not name.endswith((".py", ".html", ".json", ".md", ".yml", ".yaml", ".sh", ".txt")):
                    continue
                path = os.path.join(dirpath, name)
                if os.path.abspath(path) == os.path.abspath(__file__):
                    continue
                text = open(path, encoding="utf-8", errors="replace").read()
                for needle in banned:
                    self.assertNotIn(needle, text, path)


class GlanceTests(unittest.TestCase):
    def _base(self):
        return {"items": [{"id": "S-1", "title": "Keep this task", "area": "Personal", "kind": "task", "section": "now", "due": "", "done": False, "links": []}], "calendar": [], "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}}

    def test_missing_keys_hide_the_cards(self):
        html, _counts, _jarvis = render.render_main(self._base(), fresh_state(), now=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc))
        self.assertNotIn('id="weather"', html)
        self.assertNotIn('id="next-up"', html)
        self.assertNotIn('id="today-meet"', html)
        self.assertNotIn('id="upgrades"', html)
        self.assertIn("Keep this task", html)

    def test_schema_accepts_glance_keys_and_rejects_bad_types(self):
        payload = self._base()
        payload["weather_places"] = [{"name": "Bangkok", "lat": 13.75, "lon": 100.5}]
        payload["travel"] = [{
            "id": "T-1", "kind": "flight", "title": "Sample hop",
            "start": "2026-11-03T12:00:00+07:00", "end": "2026-11-03T16:00:00+07:00",
            "from": "BKK", "to": "CNX", "confirmation": "ABC123", "details": "Seat 12A",
            "status": "confirmed", "url": "https://example.com/trip",
        }]
        payload["upgrades"] = [{
            "flight": "DL 100", "date": "2026-11-03", "route": "BKK-SEA",
            "requested_cabin": "Delta One", "status": "Waitlisted", "position": 4,
            "checked_at": "2026-11-01T12:00:00Z", "url": "https://example.com/delta",
        }]
        payload["calendar"] = [{
            "id": "m1", "subject": "Sample call", "allDay": False,
            "start": "2026-11-01T18:00:00Z", "end": "2026-11-01T19:00:00Z",
            "join_url": "https://teams.microsoft.com/l/meetup-join/sample", "stale": False,
        }]
        validate_data(payload)
        bad = self._base()
        bad["weather_places"] = "Bangkok"
        with self.assertRaises(ValueError):
            validate_data(bad)
        bad = dict(payload)
        bad["travel"] = [dict(payload["travel"][0], kind="boat")]
        with self.assertRaises(ValueError):
            validate_data(bad)
        bad = dict(payload)
        bad["weather_places"] = [{"name": "Bangkok", "lat": "north", "lon": 1}]
        with self.assertRaises(ValueError):
            validate_data(bad)

    def test_travel_meetings_and_upgrades_render(self):
        now = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
        data = self._base()
        data["travel"] = [
            {
                "id": "T-old", "kind": "flight", "title": "Already landed",
                "start": "2026-10-01T01:00:00+07:00", "end": "2026-10-01T04:00:00+07:00",
            },
            {
                "id": "T-soon", "kind": "flight", "title": "Sample hop",
                "start": "2026-11-03T12:00:00+07:00", "end": "2026-11-03T16:00:00+07:00",
                "from": "BKK", "to": "CNX", "url": "https://example.com/trip",
            },
            {
                "id": "T-check", "kind": "flight", "title": "Morning hop",
                "start": "2026-11-01T20:00:00+07:00", "end": "2026-11-01T22:00:00+07:00",
                "url": "https://example.com/check",
            },
        ]
        data["calendar"] = [{
            "id": "m1", "subject": "Sample call", "allDay": False,
            "start": "2026-11-01T18:00:00Z", "end": "2026-11-01T19:00:00Z",
            "join_url": "https://teams.microsoft.com/l/meetup-join/sample",
            "webLink": "https://outlook.office.com/calendar/item/sample",
            "stale": False,
        }]
        data["upgrades"] = [{
            "flight": "DL 100", "date": "2026-11-03", "route": "BKK-SEA",
            "requested_cabin": "Delta One", "status": "Waitlisted", "position": 4,
            "checked_at": "2026-11-01T12:00:00Z", "url": "https://example.com/delta",
        }]
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), zone=ZoneInfo("America/Vancouver"), zone_label="Vancouver", now=now,
        )
        self.assertIn("Sample hop", html)
        self.assertNotIn("Already landed", html)
        self.assertIn("in 2 days", html)
        self.assertIn("Check-in open", html)
        self.assertIn('href="https://example.com/trip"', html)
        self.assertIn("12:00 PM", html)
        self.assertIn("Sample call", html)
        self.assertIn('class="lk joinbig"', html)
        self.assertIn("Vancouver", html)
        self.assertNotIn('id="upgrades"', html)
        card = html.split('id="next-up"', 1)[1]
        self.assertIn("Waitlisted", card)
        self.assertIn("Position 4", card)
        self.assertIn("Delta One", card)
        self.assertIn("BKK-SEA", card)
        self.assertIn('href="https://example.com/delta"', card)
        self.assertIn("Checked", card)
        self.assertNotIn("!", visible(html))

    def test_upgrade_status_renders_inside_the_matching_trip(self):
        now = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
        data = self._base()
        data["travel"] = [
            {
                "id": "T-1", "kind": "flight", "title": "DL 1001 to Osaka",
                "start": "2026-11-03T09:30:00+07:00", "end": "2026-11-03T16:00:00+07:00",
                "from": "BKK", "to": "KIX",
            },
            {
                "id": "T-2", "kind": "hotel", "title": "Namba stay",
                "start": "2026-11-03T15:00:00+09:00", "end": "2026-11-06T11:00:00+09:00",
            },
        ]
        data["upgrades"] = [
            {
                "flight": "DL 1001", "date": "2026-11-03", "route": "BKK-KIX",
                "requested_cabin": "Delta One", "status": "Waitlisted", "position": 4,
                "checked_at": "2026-11-01T12:00:00Z", "url": "https://example.com/delta",
            },
            {
                "flight": "DL 1001", "date": "2026-11-09", "route": "BKK-KIX",
                "requested_cabin": "First", "status": "Cleared", "position": 1,
                "checked_at": "2026-11-01T12:00:00Z", "url": "https://example.com/cleared",
            },
            {
                "flight": "DL 999", "date": "2026-11-08", "route": "SEA-BKK",
                "requested_cabin": "Comfort+", "status": "Requested", "position": 2,
                "checked_at": "2026-11-01T12:00:00Z", "url": "https://example.com/other",
            },
        ]
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), zone=ZoneInfo("Asia/Bangkok"), zone_label="Bangkok", now=now,
        )
        self.assertNotIn('id="upgrades"', html)
        card = html.split('id="next-up"', 1)[1]
        trip, rest = card.split("Namba stay", 1)
        self.assertIn("Waitlisted", trip)
        self.assertIn("Position 4", trip)
        self.assertIn("Delta One", trip)
        self.assertIn("BKK-KIX", trip)
        self.assertIn("Checked", trip)
        self.assertIn('href="https://example.com/delta"', trip)
        self.assertNotIn("Requested", trip)
        self.assertNotIn("Cleared", trip)
        self.assertIn("Requested", rest)
        self.assertIn("Cleared", rest)
        self.assertIn('href="https://example.com/other"', rest)
        self.assertTrue(render._upgrade_match(
            {"flight": "DL 200", "date": "2026-11-04", "route": "BKK-KIX"},
            {"title": "City hop", "from": "BKK", "to": "KIX"},
            dt.datetime(2026, 11, 4, 9, 30, tzinfo=dt.timezone(dt.timedelta(hours=7))),
        ))
        bare = self._base()
        bare["travel"] = data["travel"]
        bare["upgrades"] = []
        empty, _counts, _jarvis = render.render_main(bare, fresh_state(), now=now)
        self.assertIn("DL 1001 to Osaka", empty)
        self.assertNotIn('class="up"', empty)
        self.assertNotIn('id="upgrades"', empty)
        only = self._base()
        only["upgrades"] = data["upgrades"][:1]
        lone, _counts, _jarvis = render.render_main(
            only, fresh_state(), zone=ZoneInfo("Asia/Bangkok"), zone_label="Bangkok", now=now,
        )
        self.assertIn('id="next-up"', lone)
        self.assertIn("Waitlisted", lone.split('id="next-up"', 1)[1])
        self.assertNotIn('id="upgrades"', lone)
        self.assertNotIn("!", visible(html))

    def test_hotel_dates_weather_days_and_show_all(self):
        now = dt.datetime(2026, 10, 28, 12, tzinfo=dt.timezone.utc)
        zone = dt.timezone.utc
        data = self._base()
        trips = [
            {
                "id": "H1", "kind": "hotel", "title": "Pier stay",
                "start": "2026-10-29T00:00:00+07:00", "end": "2026-11-04T00:00:00+07:00",
                "details": "Quiet room · Late checkout · High floor",
            },
            {
                "id": "F0", "kind": "flight", "title": "Midnight hop",
                "start": "2026-10-30T00:00:00Z", "end": "2026-10-30T05:00:00Z",
            },
            {
                "id": "Fsame", "kind": "other", "title": "One moment",
                "start": "2026-11-02T18:00:00Z", "end": "2026-11-02T18:00:00Z",
            },
        ]
        for index in range(1, 5):
            trips.append({
                "id": f"Fx{index}", "kind": "flight", "title": f"Later hop {index}",
                "start": f"2026-11-0{index + 2}T15:00:00Z", "end": f"2026-11-0{index + 2}T18:00:00Z",
            })
        data["travel"] = trips
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), zone=zone, zone_label="UTC", now=now,
        )
        self.assertIn("Check-in Thu Oct 29", html)
        self.assertIn("Check-out Wed Nov 4", html)
        self.assertIn("Fri Oct 30", html)
        next_up = html.split('id="next-up"', 1)[1].split("</article>", 1)[0]
        self.assertNotIn("12:00 AM", next_up)
        before, after = html.split("Show all", 1)
        self.assertIn("Pier stay", before)
        self.assertIn("Later hop 2", before)
        self.assertIn("Later hop 3", after)
        self.assertNotIn("Later hop 3", before)
        self.assertIn("<summary>Details</summary>", html)
        self.assertIn("Quiet room", html)
        same = html.split("One moment", 1)[1].split("</div>", 1)[0]
        self.assertNotIn(" to ", same)
        card = render.weather_card([{
            "name": "Bangkok", "temp": 31, "sky": "Clear", "wind": 5,
            "days": [
                {"date": "2026-11-01", "high": 33, "low": 25, "sky": "Clear"},
                {"date": "2026-11-02", "high": 32, "low": 24, "sky": "Rain"},
                {"date": "2026-11-03", "high": 31, "low": 24, "sky": "Clouds"},
            ],
        }], today=dt.date(2026, 11, 1))
        self.assertIn(">Today<", card)
        self.assertIn(">Tomorrow<", card)
        self.assertIn(">Tue Nov 3<", card)
        self.assertNotIn("2026-11-01", card)
        self.assertNotIn("!", visible(html + card))

    def test_weather_fallback_and_cache(self):
        import weather as weather_mod
        places = [{"name": "Bangkok", "lat": 13.75, "lon": 100.5}]
        calls = []

        def boom(url):
            calls.append(url)
            raise OSError("down")

        clock = {"t": 1_700_000_000.0}
        cache = {}
        rows = weather_mod.get_forecasts(places, fetcher=boom, clock=lambda: clock["t"], cache=cache)
        self.assertTrue(rows[0]["unavailable"])
        data = self._base()
        data["weather_places"] = places
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), weather=rows, now=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc),
        )
        self.assertIn("weather unavailable", html)
        self.assertIn("Keep this task", html)
        self.assertIn("open-meteo.com", calls[0])

        calls.clear()
        payload = {
            "current": {"temperature_2m": 31.2, "weather_code": 1, "wind_speed_10m": 12.4},
            "daily": {
                "time": ["2026-11-01", "2026-11-02", "2026-11-03"],
                "temperature_2m_max": [33, 32, 31],
                "temperature_2m_min": [25, 24, 24],
                "weather_code": [1, 61, 3],
            },
        }

        def ok(url):
            calls.append(url)
            return payload

        cache = {}
        first = weather_mod.get_forecasts(places, fetcher=ok, clock=lambda: clock["t"], cache=cache)
        second = weather_mod.get_forecasts(places, fetcher=ok, clock=lambda: clock["t"] + 10, cache=cache)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first[0]["temp"], 31)
        self.assertEqual(second[0]["sky"], "Mainly clear")
        self.assertEqual(len(first[0]["days"]), 3)
        clock["t"] += weather_mod.CACHE_SECONDS + 5
        weather_mod.get_forecasts(places, fetcher=ok, clock=lambda: clock["t"], cache=cache)
        self.assertEqual(len(calls), 2)
        shown, _counts, _jarvis = render.render_main(
            data, fresh_state(), weather=first, now=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc),
        )
        self.assertIn("31 C", shown)
        self.assertIn("km/h", shown)
        self.assertNotIn("!", visible(shown))


class RedesignTests(unittest.TestCase):
    def test_quadrant_defaults_and_persisted_move(self):
        today = dt.date(2026, 10, 31)
        self.assertEqual(render.derive_quadrant({
            "section": "open", "due": "2026-10-30", "important": True, "kind": "task",
        }, today), "do_now")
        self.assertEqual(render.derive_quadrant({
            "section": "open", "due": "2026-12-01", "important": True, "kind": "task",
        }, today), "schedule")
        self.assertEqual(render.derive_quadrant({
            "section": "open", "due": "2026-10-30", "owner": "Ada", "kind": "task",
        }, today), "delegate")
        self.assertEqual(render.derive_quadrant({
            "section": "watch", "due": "", "priority": "low", "kind": "task",
        }, today), "delete")
        from actions import apply
        state = fresh_state()
        apply(state, "todo/quadrant", {"id": "S-open-1", "quadrant": "delete"}, "2026-10-31T00:00:00Z")
        data = json.load(open(SAMPLE, encoding="utf-8"))
        html, _counts, _jarvis = render.render_main(data, state, today=today, now=dt.datetime(2026, 10, 31, tzinfo=dt.timezone.utc))
        chunk = html.split('id="quadrant-delete"')[1].split('id="quadrant-')[0]
        self.assertIn("weekly note", chunk)

    def test_clone_filter_and_note_and_freshness(self):
        events = [
            {"id": "a", "subject": "Real call", "start": "2026-11-01T17:00:00Z", "end": "2026-11-01T18:00:00Z"},
            {"id": "b", "subject": "Real call (Clone)", "start": "2026-11-01T17:00:00Z", "end": "2026-11-01T18:00:00Z", "note": "Starts 10:00 AM Bangkok"},
        ]
        kept = render.drop_clones(events)
        self.assertEqual([row["id"] for row in kept], ["a"])
        self.assertEqual(render.tidy_note("Starts 10:00 AM Bangkok", "Bangkok"), "Starts")
        generated = dt.datetime(2026, 10, 30, tzinfo=dt.timezone.utc)
        now = dt.datetime(2026, 10, 31, 12, tzinfo=dt.timezone.utc)
        self.assertEqual(render.freshness_class(generated, now), "stale-red")
        self.assertEqual(render.freshness_class(now - dt.timedelta(hours=13), now), "stale-amber")
        self.assertEqual(render.freshness_class(now - dt.timedelta(hours=2), now), "")

    def test_restaurant_location_and_waiting_and_defaults(self):
        today = dt.date(2026, 11, 7)
        data = {
            "items": [],
            "calendar": [],
            "restaurants": {"city": "Sample Harbor", "as_of": "", "eat": [{"name": "North Pier Cafe", "area": "Pier", "cuisine": "Soup", "price": "20 CAD", "why": "Fallback.", "map_url": "https://example.com/a"}], "delivery": []},
            "restaurant_locations": [
                {"name": "Bangkok", "from": "2026-10-01", "until": "2026-11-07", "currency": "THB", "eat": [{"name": "Old stop", "area": "Pier", "cuisine": "Noodles", "price": "100", "why": "Last day.", "map_url": "https://example.com/b"}], "delivery": []},
                {"name": "Osaka", "from": "2026-11-07", "until": "2026-11-10", "currency": "JPY", "eat": [{"name": "Counter seat", "area": "Namba", "cuisine": "Grill", "price": "2000", "why": "New city.", "map_url": "https://example.com/c"}], "delivery": []},
            ],
            "waiting_on": [
                {"id": "W-1", "who": "Demo Person", "what": "Sign the sample note", "since": "2026-10-01", "channel": "email", "url": "https://example.com/mail"},
            ],
        }
        rates = {"cad_per": {"JPY": 0.01, "CAD": 1}}
        html, _counts, _jarvis = render.render_main(data, fresh_state(), today=today, rates=rates, now=dt.datetime(2026, 11, 7, tzinfo=dt.timezone.utc))
        self.assertIn("Counter seat", html)
        self.assertNotIn("Old stop", html)
        self.assertIn("about 20 CAD", html)
        self.assertIn("wait hot", html)
        self.assertIn("Sign the sample note", html)
        bare = {"items": [], "calendar": [], "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}}
        plain, _counts, _jarvis = render.render_main(bare, fresh_state())
        self.assertIn("Question the requirement", plain)
        self.assertIn("Delete candidates", plain)

    def test_layout_order_fx_line_and_empty_quadrants(self):
        today = dt.date(2026, 10, 31)
        data = json.load(open(SAMPLE, encoding="utf-8"))
        html, _counts, jarvis = render.render_main(
            data, fresh_state(), today=today, now=dt.datetime(2026, 10, 31, 12, tzinfo=dt.timezone.utc),
        )
        self.assertLess(html.find('id="quadrant-do_now"'), html.find('id="waiting-on"'))
        self.assertLess(html.find('id="waiting-on"'), html.find('id="quadrant-schedule"'))
        self.assertLess(html.find('id="quadrant-schedule"'), html.find('id="quadrant-delegate"'))
        self.assertLess(html.find('id="quadrant-delegate"'), html.find('id="quadrant-delete"'))
        self.assertLess(html.find('id="quadrant-delete"'), html.find('id="calendar"'))
        self.assertLess(html.find('id="calendar"'), html.find('id="restaurants"'))
        self.assertLess(html.find('id="restaurants"'), html.find('id="emails"'))
        self.assertIn("Today's calendar", html)
        self.assertNotIn('id="jarvis"', html)
        self.assertIn('id="jarvis"', jarvis)
        self.assertIn('class="home-top"', html)
        bare = {
            "items": [],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }
        plain, _counts, _jarvis = render.render_main(bare, fresh_state(), today=today)
        self.assertIn('class="quad-line" id="quadrant-schedule"', plain)
        self.assertIn("Schedule: nothing.", plain)
        self.assertIn("Waiting on: nothing.", plain)
        self.assertNotIn('class="quad q-schedule"', plain)
        rates = {
            "cad_per": {"CAD": 1, "USD": 1.396, "THB": 0.04135, "JPY": 0.00887},
            "usd_per": {"CAD": 1},
            "source": "Bank of Canada Valet",
            "date": "2026-10-30",
        }
        fx = render.fx_html(data, rates)
        self.assertIn("USD to CAD", fx)
        self.assertIn("THB to CAD", fx)
        self.assertIn("JPY to CAD", fx)
        self.assertIn("0.04135", fx)
        self.assertIn("0.00887", fx)
        self.assertNotIn("!", visible(plain + fx + jarvis))

    def test_fx_pairs_from_valet_shape(self):
        import fxrates
        payload = {"observations": [{"d": "2026-10-30", "FXUSDCAD": {"v": "1.3960"}, "FXTHBCAD": {"v": "0.04135"}, "FXJPYCAD": {"v": "0.008870"}}]}
        rates = fxrates._from_valet(payload)
        rates["usd_per"] = fxrates.usd_per(rates["cad_per"])
        self.assertAlmostEqual(rates["cad_per"]["THB"], 0.04135)
        self.assertAlmostEqual(rates["usd_per"]["THB"], 0.04135 / 1.3960, places=6)
        self.assertAlmostEqual(rates["usd_per"]["JPY"], 0.008870 / 1.3960, places=6)
        self.assertEqual(rates["source"], "Bank of Canada Valet")

    def test_quadrant_order_and_reason_labels(self):
        today = dt.date(2026, 11, 1)
        self.assertEqual(
            render.quadrant_reason({"important": True, "due": "2026-11-03", "section": "open"}, today),
            "Important, due in 2 days",
        )
        self.assertEqual(
            render.quadrant_reason({"due": "2026-10-31", "section": "open"}, today),
            "Urgent, overdue 1 day",
        )
        self.assertEqual(
            render.quadrant_reason({"section": "watch", "due": ""}, today),
            "Not urgent, no due date",
        )
        self.assertEqual(
            render.quadrant_reason({"quadrant_manual": True, "important": True, "due": "2026-11-03"}, today),
            "Moved manually",
        )
        for text in (
            "Important, due in 2 days",
            "Urgent, overdue 1 day",
            "Not urgent, no due date",
            "Moved manually",
        ):
            self.assertNotIn("\u2014", text)
            self.assertNotIn("\u2013", text)
        data = {
            "items": [
                {"id": "N1", "title": "Do the urgent thing", "area": "Personal", "kind": "task", "section": "now", "important": True, "due": "2026-11-01", "done": False, "links": []},
                {"id": "N2", "title": "Schedule the later thing", "area": "Personal", "kind": "task", "section": "open", "important": True, "due": "2026-12-01", "done": False, "links": []},
                {"id": "N3", "title": "Delegate the overdue thing", "area": "Personal", "kind": "task", "section": "open", "due": "2026-10-31", "done": False, "links": []},
                {"id": "N4", "title": "Drop the someday thing", "area": "Personal", "kind": "task", "section": "watch", "due": "", "done": False, "links": []},
            ],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }
        html, _counts, _jarvis = render.render_main(data, fresh_state(), today=today)
        positions = [html.find(f'id="quadrant-{key}"') for key in ("do_now", "schedule", "delegate", "delete")]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn(-1, positions)
        self.assertLess(html.find("Do the urgent thing"), html.find("Schedule the later thing"))
        self.assertLess(html.find("Schedule the later thing"), html.find("Delegate the overdue thing"))
        self.assertLess(html.find("Delegate the overdue thing"), html.find("Drop the someday thing"))
        self.assertIn("Important, due today", html)
        self.assertIn("Urgent, overdue 1 day", html)
        self.assertIn("Not urgent, no due date", html)
        state = fresh_state()
        apply(state, "todo/quadrant", {"id": "N2", "quadrant": "delete"}, "2026-11-01T00:00:00Z")
        moved, _counts, _jarvis = render.render_main(data, state, today=today)
        delete_chunk = moved.split('id="quadrant-delete"', 1)[1].split('id="calendar"', 1)[0]
        self.assertIn("Schedule the later thing", delete_chunk)
        self.assertIn("Moved manually", delete_chunk)

    def test_row_links_attachments_and_draft_ready(self):
        base = {
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }
        files = [{"name": f"File{i}.pdf", "url": f"https://example.com/f{i}.pdf"} for i in range(1, 6)]
        item = {
            "id": "S-1", "title": "Reply with the draft", "area": "Echandia", "kind": "email",
            "section": "now", "due": "2026-11-01", "done": False,
            "note": "Asking for a sample date that stays on one line until tapped.",
            "webLink": "https://outlook.office.com/mail/inbox/sample",
            "links": [
                {"kind": "draft", "url": "https://outlook.office.com/mail/drafts/sample"},
                {"kind": "clickup", "href": "https://app.clickup.com/t/sampletask", "label": "ClickUp sample"},
            ],
            "attachments": files,
        }
        html, _counts, _jarvis = render.render_main(
            {**base, "items": [item]}, fresh_state(), today=dt.date(2026, 11, 1),
        )
        self.assertLess(html.find("Draft ready"), html.find("Open email"))
        self.assertLess(html.find("Open email"), html.find("ClickUp sample"))
        self.assertIn('class="draftready"', html)
        self.assertIn('class="note"', html)
        self.assertIn("Asking for a sample date", html)
        head, tail = html.split("+2 more", 1)
        self.assertIn("File1.pdf", head)
        self.assertIn("File3.pdf", head)
        self.assertNotIn("File5.pdf", head)
        self.assertIn("File5.pdf", tail)
        task = dict(item, id="S-2", kind="task", links=[], webLink="https://outlook.office.com/mail/inbox/task")
        task_html, _counts, _jarvis = render.render_main({**base, "items": [task]}, fresh_state(), today=dt.date(2026, 11, 1))
        self.assertIn("Open email", task_html)
        self.assertNotIn("Draft ready", task_html)
        one = dict(item, id="S-3", links=[], webLink="", attachments=files[:1])
        one_html, _counts, _jarvis = render.render_main({**base, "items": [one]}, fresh_state(), today=dt.date(2026, 11, 1))
        self.assertIn("File1.pdf", one_html)
        self.assertNotIn("+", one_html.split("File1.pdf", 1)[1][:80])
        none = dict(item, id="S-4", links=[], webLink="", attachments=[])
        none_html, _counts, _jarvis = render.render_main({**base, "items": [none]}, fresh_state(), today=dt.date(2026, 11, 1))
        self.assertNotIn("File1.pdf", none_html)
        self.assertNotIn("Draft ready", none_html)
        self.assertNotIn("Open email", none_html)
        payload = {**base, "items": [item]}
        validate_data(payload)
        bare = {**base, "items": [{"id": "S-9", "title": "Old shape", "area": "Personal"}]}
        validate_data(bare)
        bad = {**base, "items": [dict(item, attachments=[{"name": "X", "url": "ftp://example.com/x"}])]}
        with self.assertRaises(ValueError):
            validate_data(bad)
        long_name = {**base, "items": [dict(item, attachments=[{"name": "n" * 81, "url": "https://example.com/n"}])]}
        with self.assertRaises(ValueError):
            validate_data(long_name)
        bad_draft = {**base, "items": [dict(item, links=[{"kind": "draft", "url": "mailto:a@example.com"}])]}
        with self.assertRaises(ValueError):
            validate_data(bad_draft)
        self.assertNotIn("!", visible(html))


class RobbinsTests(HttpCase):
    MORNING = [
        "What am I happy about today?",
        "What am I excited about?",
        "What am I proud of?",
        "What am I grateful for?",
        "What am I committed to today?",
    ]
    EVENING = [
        "What did I give today?",
        "What did I learn today?",
        "How did today add to my life / the future?",
    ]

    def _board(self):
        return {
            "items": [],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
            "principles": {"robbins": {"morning": self.MORNING, "evening": self.EVENING}},
        }

    def test_question_ids_ignore_list_index(self):
        first = render.question_id("morning", self.MORNING[0])
        self.assertEqual(first, render.question_id("morning", self.MORNING[0]))
        self.assertNotEqual(first, render.question_id("evening", self.MORNING[0]))
        html = render.principles_html(self._board(), 0, {})
        flipped = render.principles_html(
            {"principles": {"robbins": {"morning": list(reversed(self.MORNING)), "evening": self.EVENING}}},
            0,
            {},
        )
        self.assertIn(f'value="{first}"', html)
        self.assertIn(f'value="{first}"', flipped)
        self.assertLess(html.find(self.MORNING[0]), html.find(self.MORNING[1]))
        self.assertLess(flipped.find(self.MORNING[-1]), flipped.find(self.MORNING[0]))

    def test_toggle_persists_and_day_follows_current_location_zone(self):
        moment = dt.datetime(2026, 11, 1, 6, 0, tzinfo=dt.timezone.utc)
        bangkok_day, bangkok_zone = render.ritual_day({"HOME_TZ": "Asia/Bangkok"}, {}, moment)
        vancouver_day, vancouver_zone = render.ritual_day({"HOME_TZ": "America/Vancouver"}, {}, moment)
        missing_day, missing_zone = render.ritual_day({}, {}, moment)
        self.assertEqual((bangkok_day, bangkok_zone), ("2026-11-01", "Asia/Bangkok"))
        self.assertEqual((vancouver_day, vancouver_zone), ("2026-10-31", "America/Vancouver"))
        self.assertEqual(missing_zone, "America/Vancouver")
        self.assertNotEqual(missing_zone, "Asia/Bangkok")
        osaka_day, osaka_zone = render.ritual_day(
            {"HOME_TZ": "Asia/Bangkok"},
            {"location": {"name": "Osaka", "tz": "Asia/Tokyo"}},
            moment,
        )
        self.assertEqual(osaka_zone, "Asia/Tokyo")
        self.assertEqual(osaka_day, "2026-11-01")
        qid = render.question_id("morning", self.MORNING[0])
        state = fresh_state()
        apply(state, "question/toggle", {"id": qid, "done": True, "day": bangkok_day}, "2026-11-01T06:00:00Z")
        shown, _counts, _jarvis = render.render_main(
            self._board(), state, env={"HOME_TZ": "Asia/Bangkok"}, now=moment,
        )
        self.assertIn(" checked", question_box(shown, self.MORNING[0]))
        away, _counts, _jarvis = render.render_main(
            self._board(), state, env={"HOME_TZ": "America/Vancouver"}, now=moment,
        )
        happy = question_box(away, self.MORNING[0])
        self.assertNotIn(" checked", happy)
        later = dt.datetime(2026, 11, 1, 8, 30, tzinfo=dt.timezone.utc)
        vancouver_next, _zone = render.ritual_day({"HOME_TZ": "America/Vancouver"}, {}, later)
        self.assertEqual(vancouver_next, "2026-11-01")
        rolled, _counts, _jarvis = render.render_main(
            self._board(), state, env={"HOME_TZ": "America/Vancouver"}, now=later,
        )
        self.assertIn(" checked", question_box(rolled, self.MORNING[0]))
        apply(state, "question/toggle", {"id": qid, "done": True, "day": "2026-10-31"}, "2026-11-01T06:00:00Z")
        before_midnight = dt.datetime(2026, 11, 1, 7, 30, tzinfo=dt.timezone.utc)
        on_old_day, _counts, _jarvis = render.render_main(
            self._board(), state, env={"HOME_TZ": "America/Vancouver"}, now=before_midnight,
        )
        self.assertIn(" checked", question_box(on_old_day, self.MORNING[0]))
        after = dt.datetime(2026, 11, 2, 8, 30, tzinfo=dt.timezone.utc)
        reset, _counts, _jarvis = render.render_main(
            self._board(), state, env={"HOME_TZ": "America/Vancouver"}, now=after,
        )
        self.assertNotIn(" checked", question_box(reset, self.MORNING[0]))

    def test_question_toggle_requires_auth_and_persists(self):
        question = "What did I learn today?"
        qid = render.question_id("evening", question)
        status, _headers, _body = self.request(
            "/api/question/toggle",
            method="POST",
            data=json.dumps({"id": qid, "done": True}).encode(),
            headers={"Content-Type": "application/json"},
            auth=False,
        )
        self.assertEqual(status, 401)
        status, _headers, body = self.request(
            "/api/question/toggle",
            method="POST",
            data=json.dumps({"id": qid, "done": True, "day": "1999-01-01"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        saved = json.loads(body)
        self.assertTrue(saved["result"]["done"])
        self.assertNotEqual(saved["result"]["day"], "1999-01-01")
        status, _headers, page = self.request("/")
        self.assertEqual(status, 200)
        text = page.decode()
        self.assertIn(question, text)
        self.assertIn(" checked", question_box(text, question))
        self.assertIn('type="checkbox"', question_box(text, question))
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["questions"][saved["result"]["day"]][qid]["done"])


class VoiceTests(HttpCase):
    def _write_mail(self):
        data = self.sample()
        for item in data["items"]:
            if item.get("id") == "S-mail-1":
                item["message_id"] = "AAMk-sample"
                item["conversation_id"] = "conv-sample"
                item["subject"] = "Harbor note"
        with open(os.path.join(self.tmp.name, "data.json"), "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def test_local_answers(self):
        facts = {
            "due_today": ["File the form"],
            "do_now": ["Call the harbor"],
            "next_trip": "DL 1001 to Osaka",
            "next_trip_kind": "flight",
            "meetings": ["Budget decision"],
            "waiting": ["Ada Cole: Sign the drawing"],
            "upgrades": ["DL 1001, Waitlisted, position 4"],
        }
        self.assertEqual(voice.answer("what's due today", facts), "File the form")
        self.assertEqual(voice.answer("what is in Do now", facts), "Call the harbor")
        self.assertEqual(voice.answer("next flight", facts), "Next flight is DL 1001 to Osaka.")
        self.assertEqual(voice.answer("today's meetings", facts), "Budget decision")
        self.assertEqual(voice.answer("who am I waiting on", facts), "Ada Cole: Sign the drawing")
        self.assertEqual(voice.answer("upgrade status", facts), "DL 1001, Waitlisted, position 4")
        self.assertEqual(voice.answer("tell me a joke", facts), "I can't answer that from the board yet.")
        self.assertEqual(voice.answer("due today", {"due_today": []}), "Nothing is due today.")
        self.assertEqual(voice.answer("anything", facts, backend=lambda question, found: "Later model"), "Later model")

    def test_draft_queue_auth_bearer_and_done(self):
        self._write_mail()
        body = json.dumps({"item_id": "S-mail-1", "text": "Please send the file."}).encode()
        status, _headers, _raw = self.request(
            "/api/voice/draft_request", method="POST", data=body,
            headers={"Content-Type": "application/json"}, auth=False,
        )
        self.assertEqual(status, 401)
        status, _headers, raw = self.request(
            "/api/voice/draft_request", method="POST", data=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, raw)
        saved = json.loads(raw)["result"]
        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved["item_id"], "S-mail-1")
        self.assertEqual(saved["message_id"], "AAMk-sample")
        self.assertEqual(saved["conversation_id"], "conv-sample")
        self.assertEqual(saved["subject"], "Harbor note")
        self.assertEqual(saved["text"], "Please send the file.")
        self.assertTrue(saved["id"].startswith("V-"))
        status, _headers, page = self.request("/")
        self.assertIn(b'class="draftwait">Draft requested', page)
        status, _headers, raw = self.request("/api/voice/draft_requests?status=pending", auth=False)
        self.assertEqual(status, 503)
        self.assertIn(b"VOICE_PICKUP_TOKEN is unset", raw)
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self.request(
            "/api/voice/draft_requests?status=pending",
            auth="Bearer wrong-token",
        )
        self.assertEqual(status, 401)
        status, _headers, raw = self.request(
            "/api/voice/draft_requests?status=pending",
            auth="Bearer pickup-secret",
        )
        self.assertEqual(status, 200)
        listed = json.loads(raw)["requests"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], saved["id"])
        status, _headers, raw = self.request(
            "/api/voice/draft_requests/" + saved["id"] + "/done",
            method="POST",
            data=json.dumps({"draft_weblink": "https://outlook.office.com/mail/drafts/ready"}).encode(),
            headers={"Content-Type": "application/json"},
            auth="Bearer pickup-secret",
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["result"]["status"], "done")
        status, _headers, raw = self.request(
            "/api/voice/draft_requests?status=pending",
            auth="Bearer pickup-secret",
        )
        self.assertEqual(json.loads(raw)["requests"], [])
        status, _headers, page = self.request("/")
        row = page.decode().split('data-id="S-mail-1"', 1)[1].split("</li>", 1)[0]
        self.assertNotIn("Draft requested", row)
        self.assertIn("https://outlook.office.com/mail/drafts/ready", row)
        self.assertIn("Draft ready", row)


class DecisionTests(HttpCase):
    def _board(self, now):
        soon = (now + dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        soon_end = (now + dt.timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        later = (now + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        later_end = (now + dt.timedelta(days=3, hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "items": [{
                "id": "M1", "title": "Harbor reply", "area": "Echandia", "kind": "email", "section": "now",
                "due": "", "done": False,
                "links": [{"kind": "draft", "url": "https://outlook.office.com/mail/drafts/harbor"}],
            }],
            "calendar": [
                {"id": "cal-open", "subject": "Budget decision", "start": soon, "end": soon_end, "response": "tentative"},
                {"id": "cal-yes", "subject": "Already accepted", "start": soon, "end": soon_end, "response": "accepted"},
            ],
            "travel": [
                {"id": "T-soon", "kind": "flight", "title": "DL 1001 to Osaka", "start": soon, "end": soon_end, "confirmation": "ABC123"},
                {"id": "T-later", "kind": "flight", "title": "DL 200 later", "start": later, "end": later_end, "confirmation": "ZZZ999"},
            ],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }

    def test_window_and_empty_strip(self):
        now = dt.datetime(2026, 11, 1, 12, tzinfo=dt.timezone.utc)
        offers = decisions.proposals(self._board(now), now)
        kinds = {(row["type"], row["target"]) for row in offers}
        self.assertIn(("draft", "https://outlook.office.com/mail/drafts/harbor"), kinds)
        self.assertIn(("meeting", "cal-open"), kinds)
        self.assertNotIn(("meeting", "cal-yes"), kinds)
        self.assertIn(("checkin", "DL 1001 to Osaka|ABC123"), kinds)
        self.assertFalse(any(row["target"].startswith("DL 200") for row in offers))
        checkin = next(row for row in offers if row["type"] == "checkin")
        self.assertEqual(checkin["href"], "https://www.delta.com/mytrips/?confirmationNumber=ABC123")
        past = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gone = self._board(now)
        gone["travel"][0]["start"] = past
        self.assertFalse(any(row["type"] == "checkin" and "1001" in row["target"] for row in decisions.proposals(gone, now)))
        empty, _counts, _jarvis = render.render_main(
            {"items": [], "calendar": [], "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}},
            fresh_state(), now=now,
        )
        self.assertNotIn('id="decisions"', empty)
        shown, _counts, _jarvis = render.render_main(self._board(now), fresh_state(), now=now)
        self.assertIn('id="decisions"', shown)
        self.assertIn("Nothing is sent until you confirm in chat.", shown)
        self.assertIn("Approve", shown)
        self.assertIn("Accept", shown)
        self.assertIn("Check in", shown)
        self.assertIn("Delta check-in", shown)
        bare = {"items": [], "calendar": [{"id": "c", "subject": "Old", "start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"}], "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}}
        validate_data(bare)
        bad = dict(bare)
        bad["calendar"] = [dict(bare["calendar"][0], response="maybe")]
        with self.assertRaises(ValueError):
            validate_data(bad)

    def test_decision_auth_idempotency_undo_and_result(self):
        now = dt.datetime(2026, 11, 1, 12, tzinfo=dt.timezone.utc)
        with open(os.path.join(self.tmp.name, "data.json"), "w", encoding="utf-8") as handle:
            json.dump(self._board(now), handle)
        body = json.dumps({"type": "draft", "target": "https://outlook.office.com/mail/drafts/harbor", "choice": "approve"}).encode()
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=body, headers={"Content-Type": "application/json"}, auth=False,
        )
        self.assertEqual(status, 401)
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=body, headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, raw)
        first = json.loads(raw)["result"]
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["choice"], "approve")
        self.assertEqual(first["result_note"], "")
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=body, headers={"Content-Type": "application/json"},
        )
        second = json.loads(raw)["result"]
        self.assertEqual(second["id"], first["id"])
        changed = json.dumps({"type": "draft", "target": first["target"], "choice": "skip"}).encode()
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=changed, headers={"Content-Type": "application/json"},
        )
        self.assertEqual(json.loads(raw)["result"]["id"], first["id"])
        self.assertEqual(json.loads(raw)["result"]["choice"], "skip")
        status, _headers, raw = self.request("/api/decisions?status=queued", auth=False)
        self.assertEqual(status, 503)
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self.request("/api/decisions?status=queued", auth="Bearer no")
        self.assertEqual(status, 401)
        status, _headers, raw = self.request("/api/decisions?status=queued", auth="Bearer pickup-secret")
        self.assertEqual(len(json.loads(raw)["decisions"]), 1)
        undo = json.dumps({"type": "draft", "target": first["target"], "undo": True}).encode()
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=undo, headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["result"]["undone"])
        status, _headers, raw = self.request("/api/decisions?status=queued", auth="Bearer pickup-secret")
        self.assertEqual(json.loads(raw)["decisions"], [])
        status, _headers, raw = self.request(
            "/api/decisions", method="POST", data=body, headers={"Content-Type": "application/json"},
        )
        again = json.loads(raw)["result"]
        self.assertNotEqual(again["id"], first["id"])
        status, _headers, raw = self.request(
            "/api/decisions/" + again["id"] + "/result",
            method="POST",
            data=json.dumps({"status": "failed", "note": "Mailbox was locked"}).encode(),
            headers={"Content-Type": "application/json"},
            auth="Bearer pickup-secret",
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["result"]["result_note"], "Mailbox was locked")
        status, _headers, page = self.request("/")
        text = page.decode()
        self.assertIn("Failed", text)
        self.assertIn("Mailbox was locked", text)
        self.assertIn("Nothing is sent until you confirm in chat.", text)


class EventTests(HttpCase):
    def _post(self, path, payload, auth=True):
        return self.request(
            path,
            method="POST",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            auth=auth,
        )

    def _events(self):
        status, _headers, raw = self.request("/api/events", auth="Bearer pickup-secret")
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertIn("next_since", body)
        return body["events"], body["next_since"]

    def test_actions_record_labels_without_notes(self):
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self._post("/api/todo/toggle", {"id": "S-now-1", "done": True, "notes": "Hidden sample note text"})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/todo/toggle", {"id": "S-now-1", "done": False})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/snooze", {"id": "S-open-1", "kind": "todo", "until": "2099-01-01"})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/snooze", {"id": "S-open-1", "kind": "todo", "clear": True})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/todo/quadrant", {"id": "S-now-1", "quadrant": "delete"})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post(
            "/api/email/handled",
            {"id": "S-mail-1", "handled": True, "body": "Asking for a sample date. Not a real inbox."},
        )
        self.assertEqual(status, 200, raw)
        qid = render.question_id("morning", "What am I committed to today?")
        status, _headers, raw = self._post("/api/question/toggle", {"id": qid, "done": True, "day": "1999-01-01"})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/events", {"type": "task_tick", "item_id": "S-now-1", "data": {"note": "nope"}})
        self.assertEqual(status, 400, raw)
        status, _headers, raw = self._post(
            "/api/events",
            {
                "type": "restaurant",
                "label": "North Pier Cafe",
                "kind": "eat",
                "area": "Pier",
                "place": "Sample Harbor",
                "why": "Sample place near the demo dock. Quiet enough to review a checklist.",
            },
        )
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self._post("/api/events", {"type": "filter", "area": "Echandia"})
        self.assertEqual(status, 200, raw)
        board = {
            "items": [{
                "id": "M1", "title": "Harbor reply", "area": "Echandia", "kind": "email", "section": "now",
                "due": "", "done": False, "note": "Do not copy this email body.",
                "links": [{"kind": "draft", "url": "https://outlook.office.com/mail/drafts/harbor"}],
            }],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }
        with open(os.path.join(self.tmp.name, "data.json"), "w", encoding="utf-8") as handle:
            json.dump(board, handle)
        status, _headers, raw = self._post(
            "/api/decisions",
            {"type": "draft", "target": "https://outlook.office.com/mail/drafts/harbor", "choice": "approve"},
        )
        self.assertEqual(status, 200, raw)
        decision_id = json.loads(raw)["result"]["id"]
        status, _headers, raw = self._post(
            "/api/decisions",
            {"type": "draft", "target": "https://outlook.office.com/mail/drafts/harbor", "undo": True},
        )
        self.assertEqual(status, 200, raw)

        rows, _next = self._events()
        by_type = {}
        for row in rows:
            by_type.setdefault(row["type"], []).append(row)
        self.assertEqual([row["data"]["done"] for row in by_type["task_tick"]], [True, False])
        self.assertEqual(by_type["task_tick"][0]["item_id"], "S-now-1")
        self.assertEqual(by_type["task_tick"][0]["area"], "Echandia")
        self.assertEqual(by_type["task_tick"][0]["data"]["label"], "Sample: confirm the harbor demo checklist")
        self.assertEqual(by_type["snooze"][0]["data"]["until"], "2099-01-01")
        self.assertIsNone(by_type["snooze"][1]["data"]["until"])
        self.assertEqual(by_type["snooze"][0]["data"]["kind"], "todo")
        move = by_type["quadrant"][0]
        self.assertEqual(move["data"]["from"], "do_now")
        self.assertEqual(move["data"]["to"], "delete")
        self.assertEqual(by_type["email_handled"][0]["item_id"], "S-mail-1")
        self.assertTrue(by_type["email_handled"][0]["data"]["handled"])
        self.assertEqual(by_type["email_handled"][0]["data"]["label"], "Sample email: reply to demo.sender@example.com")
        robbins = by_type["robbins"][0]
        self.assertEqual(robbins["item_id"], qid)
        self.assertEqual(robbins["data"]["section"], "morning")
        self.assertEqual(robbins["data"]["label"], "What am I committed to today?")
        self.assertNotEqual(robbins["data"]["day"], "1999-01-01")
        self.assertTrue(robbins["data"]["done"])
        restaurant = by_type["restaurant"][0]
        self.assertEqual(restaurant["data"]["label"], "North Pier Cafe")
        self.assertEqual(restaurant["data"]["kind"], "eat")
        self.assertEqual(restaurant["area"], "Pier")
        self.assertNotIn("item_id", restaurant)
        self.assertEqual(by_type["filter"][0]["area"], "Echandia")
        self.assertEqual(by_type["filter"][0]["data"]["area"], "Echandia")
        taps = by_type["decision"]
        self.assertEqual(taps[0]["data"]["choice"], "approve")
        self.assertEqual(taps[0]["data"]["decision_type"], "draft")
        self.assertEqual(taps[0]["data"]["target"], "https://outlook.office.com/mail/drafts/harbor")
        self.assertEqual(taps[0]["data"]["decision_id"], decision_id)
        self.assertEqual(taps[0]["item_id"], "M1")
        self.assertEqual(taps[0]["data"]["label"], "Harbor reply")
        self.assertTrue(taps[1]["data"]["undo"])
        self.assertEqual(taps[1]["data"]["choice"], "approve")
        blob = json.dumps(rows)
        for secret in (
            "Hidden sample note text",
            "Fake task for local development.",
            "Asking for a sample date. Not a real inbox.",
            "Do not copy this email body.",
            "Practice the board without real data.",
            "Sample place near the demo dock",
        ):
            self.assertNotIn(secret, blob)
        for row in rows:
            self.assertTrue(row["id"].startswith("E-"))
            self.assertRegex(row["ts"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
            self.assertNotIn("note", row["data"])
            self.assertNotIn("notes", row["data"])
            self.assertNotIn("body", row["data"])
            self.assertNotIn("why", row["data"])
        status, _headers, raw = self.request("/api/state", auth="Bearer " + self.token)
        remote = json.loads(raw)
        self.assertNotIn("events", remote)
        self.assertNotIn("log", remote)

    def test_pickup_auth_paging_and_retention(self):
        status, _headers, raw = self.request("/api/events")
        self.assertEqual(status, 503, raw)
        self.assertIn(b"VOICE_PICKUP_TOKEN is unset", raw)
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self.request("/api/events")
        self.assertEqual(status, 401, raw)
        status, _headers, raw = self.request("/api/events", auth="Bearer no")
        self.assertEqual(status, 401, raw)
        status, _headers, raw = self.request("/api/events?since=yesterday", auth="Bearer pickup-secret")
        self.assertEqual(status, 400, raw)
        status, _headers, raw = self.request("/api/events?limit=5001", auth="Bearer pickup-secret")
        self.assertEqual(status, 400, raw)
        status, _headers, raw = self._post(
            "/api/events",
            {"type": "filter", "area": "Personal"},
            auth=False,
        )
        self.assertEqual(status, 401, raw)
        status, _headers, raw = self.request(
            "/api/events",
            method="POST",
            data=b'{"type":"filter","area":"FiFi4"}',
            headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403, raw)
        for area in ("All", "Echandia", "Personal"):
            status, _headers, raw = self._post("/api/events", {"type": "filter", "area": area})
            self.assertEqual(status, 200, raw)
        first, cursor = self._events()
        self.assertEqual([row["data"]["area"] for row in first], ["All", "Echandia", "Personal"])
        seen = []
        walk = ""
        for _ in range(6):
            path = "/api/events?limit=1" + (("&since=" + walk) if walk else "")
            status, _headers, raw = self.request(path, auth="Bearer pickup-secret")
            body = json.loads(raw)
            if not body["events"]:
                break
            for row in body["events"]:
                self.assertNotIn(row["id"], seen)
                seen.append(row["id"])
            self.assertNotEqual(body["next_since"], walk)
            walk = body["next_since"]
        self.assertEqual(seen, [row["id"] for row in first])
        status, _headers, raw = self.request(
            "/api/events?since=" + cursor,
            auth="Bearer pickup-secret",
        )
        self.assertEqual(json.loads(raw)["events"], [])
        self.assertEqual(json.loads(raw)["next_since"], cursor)
        moment = dt.datetime.now(dt.timezone.utc)
        state = fresh_state()
        state["events"] = [
            {"id": "E-oldoldoldold", "ts": events.stamp(moment - dt.timedelta(days=181)), "type": "filter", "area": "All", "data": {"area": "All"}},
            {"id": "E-keptkeptkept", "ts": events.stamp(moment), "type": "filter", "area": "All", "data": {"area": "All"}},
        ]
        store.atomic_write_json(os.path.join(self.tmp.name, "state.json"), state)
        status, _headers, raw = self.request("/api/events?limit=10", auth="Bearer pickup-secret")
        kept = json.loads(raw)["events"]
        self.assertEqual([row["id"] for row in kept], ["E-keptkeptkept"])
        stored = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertEqual([row["id"] for row in stored["events"]], ["E-keptkeptkept"])

    def test_toggle_is_readable_and_bare_date_since_is_accepted(self):
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self._post("/api/todo/toggle", {"id": "S-now-1", "done": True})
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self.request("/api/events?since=2026-01-01", auth="Bearer pickup-secret")
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertEqual(len(body["events"]), 1)
        event = body["events"][0]
        self.assertEqual(event["type"], "task_tick")
        self.assertEqual(event["item_id"], "S-now-1")
        self.assertTrue(event["data"]["done"])
        self.assertNotIn("note", event["data"])
        status, _headers, raw = self.request(
            "/api/events?since=2026-01-01T00:00:00Z",
            auth="Bearer pickup-secret",
        )
        self.assertEqual(len(json.loads(raw)["events"]), 1)
        status, _headers, raw = self.request("/api/events?since=not-a-date", auth="Bearer pickup-secret")
        self.assertEqual(status, 400, raw)
        status, _headers, raw = self.request(
            "/form/events",
            method="POST",
            data=b"type=filter&area=Aurora",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200, raw)
        status, _headers, raw = self.request("/api/events?since=2026-01-01", auth="Bearer pickup-secret")
        kinds = [row["type"] for row in json.loads(raw)["events"]]
        self.assertEqual(kinds, ["task_tick", "filter"])

    def test_retention_boundary_and_same_second_page(self):
        now = dt.datetime(2026, 11, 1, 12, tzinfo=dt.timezone.utc)
        state = {"events": [
            {"id": "E-toooldoldold", "ts": events.stamp(now - dt.timedelta(days=180, seconds=1)), "type": "filter", "area": "All", "data": {"area": "All"}},
            {"id": "E-edgeedgeedge", "ts": events.stamp(now - dt.timedelta(days=180)), "type": "filter", "area": "All", "data": {"area": "All"}},
        ]}
        self.assertTrue(events.prune(state, now))
        self.assertEqual([row["id"] for row in state["events"]], ["E-edgeedgeedge"])
        shared = events.stamp(now)
        later = events.stamp(now + dt.timedelta(seconds=2))
        state = {"events": [
            {"id": "E-aaaaaaaaaaaa", "ts": shared, "type": "filter", "area": "All", "data": {"area": "All"}},
            {"id": "E-bbbbbbbbbbbb", "ts": shared, "type": "filter", "area": "Echandia", "data": {"area": "Echandia"}},
            {"id": "E-cccccccccccc", "ts": later, "type": "filter", "area": "Personal", "data": {"area": "Personal"}},
        ]}
        page, nxt, _changed = events.select(state, None, 2, now)
        self.assertEqual([row["id"] for row in page], ["E-aaaaaaaaaaaa", "E-bbbbbbbbbbbb"])
        self.assertEqual(nxt, shared)
        rest, _nxt, _changed = events.select(state, events.parse_time(shared), 2, now, shared)
        self.assertEqual([row["id"] for row in rest], ["E-cccccccccccc"])
        split = {"events": [
            {"id": "E-111111111111", "ts": shared, "type": "filter", "area": "All", "data": {"area": "All"}},
            {"id": "E-222222222222", "ts": later, "type": "filter", "area": "Echandia", "data": {"area": "Echandia"}},
            {"id": "E-333333333333", "ts": later, "type": "filter", "area": "Personal", "data": {"area": "Personal"}},
        ]}
        page, nxt, _changed = events.select(split, None, 2, now)
        self.assertEqual([row["id"] for row in page], ["E-111111111111"])
        self.assertEqual(nxt, shared)
        rest, _nxt, _changed = events.select(split, events.parse_time(nxt), 2, now, nxt)
        self.assertEqual([row["id"] for row in rest], ["E-222222222222", "E-333333333333"])

    def test_restaurant_link_markup_is_unchanged_aside_from_log_fields(self):
        data = json.load(open(SAMPLE, encoding="utf-8"))
        html, _counts, _jarvis = render.render_main(data, fresh_state(), today=dt.date(2026, 10, 30))
        self.assertIn('href="https://example.com/maps/north-pier-cafe"', html)
        self.assertIn('data-rkind="eat"', html)
        self.assertIn('data-rlabel="North Pier Cafe"', html)
        self.assertIn('data-rarea="Pier"', html)
        self.assertIn(">Map</a>", html)
        self.assertIn('data-rkind="delivery"', html)
        self.assertIn('data-rlabel="Harbor Bowl"', html)
        self.assertNotIn('data-rlabel="Sample place', html)
        self.assertNotIn("<h2>Events", html)
        script = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn('type: "filter"', script)
        self.assertIn('type: "restaurant"', script)


class AreaFilterTests(HttpCase):
    def _board(self):
        return {
            "items": [
                {"id": "T-ech", "title": "Echandia task", "area": "Echandia", "kind": "task", "section": "now", "due": "", "done": False, "links": []},
                {"id": "T-aur", "title": "Aurora task", "area": "Aurora", "kind": "task", "section": "open", "due": "", "done": False, "links": []},
                {"id": "T-wait", "title": "Personal waiting row", "area": "Personal", "kind": "task", "section": "waiting", "due": "", "done": False, "links": []},
            ],
            "calendar": [],
            "restaurants": {
                "city": "Sample Harbor",
                "as_of": "",
                "eat": [{"name": "North Pier Cafe", "area": "554 LLC", "cuisine": "Soup", "price": "20 CAD", "why": "Neighborhood, not a board area.", "map_url": "https://example.com/a"}],
                "delivery": [],
            },
            "money": [{
                "id": "M-554",
                "who": "Harbor lease",
                "direction": "owed_to_me",
                "amount": "10.00",
                "currency": "USD",
                "area": "554 LLC",
                "due": "",
                "note": "",
                "href": "",
            }],
        }

    def test_extra_area_chips_follow_rows_and_filter(self):
        sample = json.load(open(SAMPLE, encoding="utf-8"))
        plain = render.chips_html("All", sample, fresh_state())
        self.assertIn('data-area="Personal"', plain)
        self.assertNotIn("554 LLC", plain)
        self.assertNotIn("Aurora", plain)
        restaurant_only = self._board()
        restaurant_only["items"] = [restaurant_only["items"][0]]
        restaurant_only["money"] = []
        hidden = render.chips_html("All", restaurant_only, fresh_state())
        self.assertNotIn("554 LLC", hidden)
        self.assertNotIn("Aurora", hidden)
        shown = render.chips_html("All", self._board(), fresh_state())
        self.assertLess(shown.find('data-area="Personal"'), shown.find('data-area="554 LLC"'))
        self.assertLess(shown.find('data-area="554 LLC"'), shown.find('data-area="Aurora"'))
        money_only = self._board()
        money_only["items"] = [money_only["items"][0]]
        money_chips = render.chips_html("All", money_only, fresh_state())
        self.assertIn('data-area="554 LLC"', money_chips)
        self.assertNotIn('data-area="Aurora"', money_chips)
        filtered, _counts, _jarvis = render.render_main(self._board(), fresh_state(), area="554 LLC")
        self.assertIn("Harbor lease", filtered)
        self.assertNotIn("Echandia task", filtered)
        self.assertNotIn("Aurora task", filtered)
        self.assertNotIn("Personal waiting row", filtered)
        everyone, _counts, _jarvis = render.render_main(self._board(), fresh_state(), area="All")
        self.assertIn("Personal waiting row", everyone)
        self.assertIn(">Echandia</option>", filtered)
        self.assertNotIn("554 LLC</option>", filtered)
        other, _counts, _jarvis = render.render_main(self._board(), fresh_state(), area="Aurora")
        self.assertIn("Aurora task", other)
        self.assertNotIn("Harbor lease", other)
        self.assertNotIn("Echandia task", other)
        with open(os.path.join(self.tmp.name, "data.json"), "w", encoding="utf-8") as handle:
            json.dump(self._board(), handle)
        status, _headers, page = self.request("/?area=554%20LLC")
        self.assertEqual(status, 200, page)
        text = page.decode()
        self.assertIn('class="chip on" data-area="554 LLC"', text)
        self.assertIn("Harbor lease", text)
        self.assertNotIn("Aurora task", text)
        status, _headers, raw = self.request(
            "/api/events",
            method="POST",
            data=json.dumps({"type": "filter", "area": "554 LLC"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["result"]["area"], "554 LLC")


class WatchTests(HttpCase):
    def _page(self, now, state=None, env=None):
        data = {"items": [], "calendar": [], "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []}}
        return render.render_main(
            data,
            state or fresh_state(),
            now=now,
            env=env or {"DISPLAY_TZ": "Asia/Bangkok", "HOME_TZ": "Asia/Bangkok"},
        )[0]

    def test_default_countdown_zones_and_expiry(self):
        now = dt.datetime(2026, 11, 2, 12, tzinfo=dt.timezone.utc)
        html = self._page(now)
        self.assertIn("fifi4.com", html)
        self.assertIn("https://fifi4.com", html)
        self.assertIn("PT Thu Nov 5, 12:00 AM", html)
        self.assertIn("Bangkok Thu Nov 5, 3:00 PM", html)
        self.assertIn("2d 20h", html)
        self.assertIn("Expired at Dynadot Oct 6. Watching every 2 h for auction or renewal.", html)
        self.assertIn("30-day grace period.", html)
        self.assertLess(html.find('class="watches"'), html.find('id="next-up"') if 'id="next-up"' in html else len(html))
        later = self._page(dt.datetime(2026, 11, 6, tzinfo=dt.timezone.utc))
        left = later.split('class="left"', 1)[1].split("</p>", 1)[0]
        self.assertIn("Target reached, checking status", left)

    def test_ingest_omission_keeps_the_saved_target(self):
        status, _headers, raw = self.request(
            "/api/watches/fifi4.com",
            method="POST",
            data=json.dumps({"target_iso": "2026-11-08T00:00:00"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 503, raw)
        self.cfg.voice_pickup_token = "pickup-secret"
        status, _headers, raw = self.request(
            "/api/watches/fifi4.com",
            method="POST",
            data=json.dumps({"target_iso": "2026-11-08T00:00:00"}).encode(),
            headers={"Content-Type": "application/json"},
            auth="Bearer no",
        )
        self.assertEqual(status, 401, raw)
        status, _headers, raw = self.request(
            "/api/watches/fifi4.com",
            method="POST",
            data=json.dumps({"target_iso": "2026-11-08T00:00:00"}).encode(),
            headers={"Content-Type": "application/json"},
            auth="Bearer pickup-secret",
        )
        self.assertEqual(status, 200, raw)
        watch = json.loads(raw)["watch"]
        self.assertEqual(watch["id"], "fifi4.com")
        self.assertEqual(watch["target_iso"], "2026-11-08T00:00:00")
        self.assertEqual(watch["target_tz"], "America/Los_Angeles")
        self.assertIn("Expired at Dynadot", watch["status"])
        status, _headers, page = self.request("/")
        self.assertIn("PT Sun Nov 8, 12:00 AM", page.decode())
        status, _headers, body = self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(self.sample()).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _headers, page = self.request("/")
        self.assertIn("PT Sun Nov 8, 12:00 AM", page.decode())
        self.assertNotIn("PT Thu Nov 5, 12:00 AM", page.decode())
        pushed = self.sample()
        pushed["watches"] = [{"id": "fifi4.com", "target_iso": "2026-11-09T00:00:00"}]
        status, _headers, body = self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(pushed).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _headers, page = self.request("/")
        text = page.decode()
        self.assertIn("PT Mon Nov 9, 12:00 AM", text)
        self.assertNotIn("PT Sun Nov 8, 12:00 AM", text)
        bad = self.sample()
        bad["watches"] = [{"id": "fifi4.com", "target_tz": "Not/AZone"}]
        status, _headers, body = self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(bad).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400, body)
        status, _headers, page = self.request("/")
        self.assertIn("Nov 9", page.decode())


class ChecklistTests(HttpCase):
    def _between(self, html, start, end):
        left = html.find(f'id="{start}"')
        right = html.find(f'id="{end}"', left + 1)
        self.assertGreaterEqual(left, 0, start)
        self.assertGreater(right, left, end)
        return html[left:right]

    def _ingest(self, payload):
        return self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(payload).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )

    def _toggle(self, item_id, done):
        return self.request(
            "/api/todo/toggle",
            method="POST",
            data=json.dumps({"id": item_id, "done": done}).encode(),
            headers={"Content-Type": "application/json"},
        )

    def test_checkboxes_render_for_each_section(self):
        today = dt.date(2026, 10, 30)
        html, _counts, _jarvis = render.render_main(
            self.sample(),
            fresh_state(),
            today=today,
            now=dt.datetime(2026, 10, 30, 18, tzinfo=dt.timezone.utc),
        )
        do_now = self._between(html, "quadrant-do_now", "waiting-on")
        waiting = self._between(html, "waiting-on", "quadrant-schedule")
        rest = self._between(html, "quadrant-schedule", "calendar")
        calendar = self._between(html, "calendar", "restaurants")
        emails = self._between(html, "emails", "money")
        money = self._between(html, "money", "principles")
        principles = html[html.find('id="principles"') :]
        self.assertIn('type="checkbox"', do_now)
        self.assertIn('name="done"', do_now)
        self.assertIn('type="checkbox"', rest)
        self.assertIn('type="checkbox"', waiting)
        self.assertRegex(waiting, r'<li class="it wait[^"]*" id="i-')
        self.assertIn('name="handled"', emails)
        self.assertIn('type="checkbox"', emails)
        self.assertIn('type="checkbox"', question_box(principles, "Question the requirement"))
        self.assertIn('type="checkbox"', question_box(principles, "Read the sample task."))
        self.assertIn('type="checkbox"', question_box(principles, "What am I committed to today?"))
        self.assertIn("read-only", money)
        self.assertNotIn('type="checkbox"', money)
        self.assertIn("read-only", calendar)
        self.assertNotIn('type="checkbox"', calendar)
        self.assertIn("read-only", question_box(calendar, "Sample harbor check-in"))
        status, _headers, page = self.request("/")
        self.assertEqual(status, 200)
        served = page.decode()
        self.assertIn('type="checkbox"', served)
        self.assertIn(">read-only<", served)
        self.assertNotIn('<button class="ck', served)

    def test_ingest_done_ids_marks_items_and_rejects_a_bad_list(self):
        payload = self.sample()
        payload["done_ids"] = ["S-now-1", "L-C-030"]
        status, _headers, body = self._ingest(payload)
        self.assertEqual(status, 200, body)
        remote = json.loads(body)
        self.assertEqual(remote["done_ids"], 2)
        self.assertEqual(remote["undone_ids"], 0)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])
        self.assertTrue(state["todos"]["L-C-030"]["done"])
        self.assertEqual(state["done_sync"], {})
        status, _headers, page = self.request("/")
        row = question_box(page.decode(), "Sample: confirm the harbor demo checklist")
        self.assertIn('class="it done"', row)
        self.assertIn(" checked", row)
        bad = self.sample()
        bad["notes"] = ["should not land"]
        bad["done_ids"] = "S-now-1"
        status, _headers, body = self._ingest(bad)
        self.assertEqual(status, 400, body)
        stored = json.load(open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8"))
        self.assertNotIn("should not land", json.dumps(stored))
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["L-C-030"]["done"])

    def test_board_ticks_survive_reingest_until_explicitly_undone(self):
        status, _headers, body = self._toggle("S-now-1", True)
        self.assertEqual(status, 200, body)
        pushed = self.sample()
        for item in pushed["items"]:
            if item["id"] == "S-now-1":
                item["done"] = False
                item["title"] = "Sample: renamed by the data push"
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])
        status, _headers, page = self.request("/")
        self.assertIn("Sample: renamed by the data push", page.decode())
        self.assertIn(" checked", question_box(page.decode(), "Sample: renamed by the data push"))

        pushed["done_ids"] = ["L-C-999"]
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])

        status, _headers, body = self._toggle("S-now-1", False)
        self.assertEqual(status, 200, body)
        pushed["done_ids"] = ["S-now-1"]
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertFalse(state["todos"]["S-now-1"]["done"])
        self.assertFalse(state["done_sync"]["S-now-1"]["done"])
        status, _headers, page = self.request("/")
        row = question_box(page.decode(), "Sample: renamed by the data push")
        self.assertNotIn(" checked", row)
        self.assertNotIn('class="it done"', row)

        status, _headers, body = self._toggle("S-now-1", True)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        observed = state["done_sync"]["S-now-1"]["at"]
        pushed.pop("done_ids", None)
        pushed["done_ack"] = [{"id": "S-now-1", "at": observed}]
        pushed["undone_ids"] = ["S-now-1"]
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])
        self.assertNotIn("S-now-1", state["done_sync"])

        pushed.pop("done_ack")
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertFalse(state["todos"]["S-now-1"]["done"])

        pushed.pop("undone_ids")
        pushed["done_ids"] = ["S-now-1"]
        status, _headers, body = self._ingest(pushed)
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])

    def test_done_sync_round_trip(self):
        status, _headers, _body = self.request("/api/done-sync", auth=False)
        self.assertEqual(status, 401)
        status, _headers, body = self.request(
            "/api/done-sync",
            method="POST",
            data=b"{}",
            auth=False,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 401)
        status, _headers, body = self.request("/api/done-sync", auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["pending"], [])

        status, _headers, body = self._toggle("S-now-1", True)
        self.assertEqual(status, 200, body)
        status, _headers, body = self.request(
            "/api/email/handled",
            method="POST",
            data=json.dumps({"id": "S-mail-1", "handled": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        qid = render.question_id("evening", "What did I learn today?")
        status, _headers, body = self.request(
            "/api/question/toggle",
            method="POST",
            data=json.dumps({"id": qid, "done": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)

        status, _headers, body = self.request("/api/done-sync", auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        pending = json.loads(body)["pending"]
        self.assertEqual([row["id"] for row in pending], ["S-now-1"])
        self.assertTrue(pending[0]["done"])
        self.assertTrue(pending[0]["at"])
        status, _headers, body = self.request("/api/done-sync")
        self.assertEqual(json.loads(body)["pending"][0]["id"], "S-now-1")

        status, _headers, body = self.request(
            "/api/done-sync",
            method="POST",
            data=json.dumps({"acks": [{"id": "S-now-1", "at": "1999-01-01T00:00:00Z"}]}).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        remote = json.loads(body)
        self.assertEqual(remote["acked"], [])
        self.assertEqual(remote["pending"][0]["id"], "S-now-1")

        status, _headers, body = self.request(
            "/api/done-sync",
            method="POST",
            data=json.dumps({"ids": ["S-now-1"]}).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        remote = json.loads(body)
        self.assertEqual(remote["acked"], ["S-now-1"])
        self.assertEqual(remote["pending"], [])
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["S-now-1"]["done"])
        self.assertNotIn(qid, state["done_sync"])
        self.assertNotIn("S-mail-1", state["done_sync"])

        status, _headers, body = self.request(
            "/api/done-sync",
            method="POST",
            data=b"{}",
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400, body)


class BoardFitTests(HttpCase):
    def _base(self):
        return {
            "items": [],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        }

    def _ingest(self, payload):
        return self.request(
            "/api/ingest",
            method="POST",
            data=json.dumps(payload).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )

    def test_default_clocks_are_white_rock_vancouver_and_amsterdam(self):
        moment = dt.datetime(2026, 11, 30, 18, tzinfo=dt.timezone.utc)
        clocks = render.clocks_html(moment, env={})
        self.assertEqual(clocks.count("data-tz="), 3)
        self.assertLess(clocks.find(">White Rock BC<"), clocks.find(">Vancouver<"))
        self.assertLess(clocks.find(">Vancouver<"), clocks.find(">Amsterdam<"))
        self.assertIn(">Home<", clocks)
        self.assertNotIn("Bangkok", clocks)
        placed = {"location": {"label": "White Rock BC", "tz": "America/Vancouver"}}
        rows = render.clock_rows({"HOME_TZ": "Asia/Bangkok", "HOME_LABEL": "Bangkok"}, placed)
        self.assertEqual([row[0] for row in rows], ["White Rock BC", "Vancouver", "Amsterdam"])
        self.assertEqual(rows[0][1], "America/Vancouver")
        data = self._base()
        data["location"] = {"label": "White Rock BC", "tz": "America/Vancouver"}
        data["calendar"] = [{
            "id": "m-wr",
            "subject": "Harbor check",
            "allDay": False,
            "start": "2026-11-30T18:00:00Z",
            "end": "2026-11-30T19:00:00Z",
        }]
        html, _counts, _jarvis = render.render_main(
            data,
            fresh_state(),
            env={"HOME_TZ": "Asia/Bangkok", "DISPLAY_TZ": "Asia/Bangkok"},
            now=moment,
        )
        self.assertIn("Meetings today Mon Nov 30 White Rock BC", html)
        self.assertNotIn("Bangkok", html.split('id="calendar"', 1)[1].split("</h2>", 1)[0])

    def test_source_tag_dedupe_and_done_state_stay_on_item_id(self):
        payload = self._base()
        payload["items"] = [
            {
                "id": "A-1",
                "title": "Keep the first copy",
                "area": "Personal",
                "kind": "task",
                "section": "now",
                "due": "2026-11-30",
                "done": False,
                "business": "echandia",
                "source": {"kind": "todoist", "id": "td-9", "url": "https://todoist.com/showTask?id=td-9"},
            },
            {
                "id": "A-2",
                "title": "Drop the second copy",
                "area": "Personal",
                "kind": "task",
                "section": "now",
                "due": "",
                "done": False,
                "business": "fifi4",
                "source": {"kind": "todoist", "id": "td-9", "url": "https://todoist.com/showTask?id=td-9"},
            },
            {
                "id": "B-1",
                "title": "Shown original",
                "area": "FiFi4",
                "kind": "task",
                "section": "now",
                "due": "",
                "done": False,
                "business": "fifi4",
                "source": {"kind": "clickup", "id": "cu-1", "url": "https://app.clickup.com/t/cu-1"},
            },
            {
                "id": "B-2",
                "title": "Hidden duplicate",
                "area": "Echandia",
                "kind": "task",
                "section": "now",
                "due": "",
                "done": False,
                "business": "echandia",
                "dupe_of": "B-1",
                "source": {"kind": "notion", "id": "no-1", "url": "https://www.notion.so/no-1"},
            },
        ]
        status, _headers, body = self._ingest(payload)
        self.assertEqual(status, 200, body)
        stored = json.load(open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8"))
        ids = [item["id"] for item in stored["items"]]
        self.assertEqual(ids, ["A-1", "B-1"])
        status, _headers, body = self.request(
            "/api/todo/toggle",
            method="POST",
            data=json.dumps({"id": "A-1", "done": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertTrue(state["todos"]["A-1"]["done"])
        self.assertNotIn("A-2", state["todos"])
        status, _headers, page = self.request("/")
        text = page.decode()
        self.assertIn("Keep the first copy", text)
        self.assertNotIn("Drop the second copy", text)
        self.assertIn("Shown original", text)
        self.assertNotIn("Hidden duplicate", text)
        self.assertIn('class="src-tag src-todoist"', text)
        self.assertIn('href="https://todoist.com/showTask?id=td-9"', text)
        self.assertIn(">Todoist</a>", text)
        self.assertIn('data-business="echandia"', text)
        self.assertIn('data-business="fifi4"', text)
        self.assertIn('type="checkbox"', text)
        row = text.split("Keep the first copy", 1)[0]
        self.assertIn(" checked", row[-400:])

    def test_business_chips_stay_separate_and_are_remembered_in_the_page(self):
        html = render.business_chips_html()
        for label in ("All", "Echandia", "FiFi4", "3D Maritime", "554", "Personal"):
            self.assertIn(label, html)
        self.assertLess(html.find('data-business="echandia"'), html.find('data-business="fifi4"'))
        self.assertNotEqual(html.find('data-business="echandia"'), html.find('data-business="fifi4"'))
        script = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn("cockpit-business", script)
        self.assertIn('data-business="3dm"', script)
        style = script
        self.assertIn("--ech:", style)
        self.assertIn("--fif:", style)
        self.assertNotEqual(style.find("--ech:"), style.find("--fif:"))
        data = self._base()
        data["items"] = [
            {"id": "E-1", "title": "Echandia only", "area": "Echandia", "kind": "task", "business": "echandia", "section": "now", "due": "", "done": False},
            {"id": "F-1", "title": "FiFi4 only", "area": "FiFi4", "kind": "task", "business": "fifi4", "section": "now", "due": "", "done": False},
        ]
        page, _counts, _jarvis = render.render_main(data, fresh_state(), today=dt.date(2026, 11, 30))
        ech = page.split("Echandia only", 1)[0]
        self.assertIn('data-business="echandia"', ech[-500:])
        fif = page.split("FiFi4 only", 1)[0]
        self.assertIn('data-business="fifi4"', fif[-500:])
        self.assertIn("biz-echandia", page)
        self.assertIn("biz-fifi4", page)

    def test_notion_brief_button(self):
        data = self._base()
        hidden, _counts, _jarvis = render.render_main(data, fresh_state())
        self.assertNotIn("Today's brief", hidden)
        data["notion_brief_url"] = "https://www.notion.so/today-brief"
        shown = render.brief_html(data)
        self.assertIn("Today's brief", shown)
        self.assertIn('href="https://www.notion.so/today-brief"', shown)
        bad = self._base()
        bad["notion_brief_url"] = "javascript:alert(1)"
        status, _headers, body = self._ingest(bad)
        self.assertEqual(status, 400, body)

    def test_nudge_queues_a_draft_and_never_sends_mail(self):
        import inspect
        import nudge
        import server

        source = inspect.getsource(nudge) + inspect.getsource(server)
        self.assertNotIn("smtplib", source)
        self.assertNotIn("graph.microsoft", source)
        script = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn('op === "nudge"', script)
        self.assertIn("submitViaFrame", script)
        data = self._base()
        data["waiting_on"] = [{
            "id": "W-9",
            "who": "Demo Person",
            "what": "Send the sample note",
            "since": "2026-11-01",
            "channel": "email",
            "url": "https://outlook.office.com/mail/sent/sample",
            "area": "FiFi4",
            "business": "fifi4",
        }]
        html, _counts, _jarvis = render.render_main(data, fresh_state(), today=dt.date(2026, 11, 30))
        self.assertIn("Draft nudge", html)
        self.assertIn('action="form/nudge"', html)
        self.assertIn('type="checkbox"', html.split("Send the sample note", 1)[0][-800:])
        status, _headers, _body = self.request(
            "/api/nudge",
            method="POST",
            data=json.dumps({"id": "W-9"}).encode(),
            headers={"Content-Type": "application/json"},
            auth=False,
        )
        self.assertEqual(status, 401)
        status, _headers, body = self.request(
            "/api/nudge",
            method="POST",
            data=json.dumps({"id": "W-9"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        queued = render.render_main(data, json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8")), today=dt.date(2026, 11, 30))[0]
        self.assertIn(">Queued<", queued)
        self.assertNotIn("Draft nudge", queued)
        status, _headers, body = self.request("/api/nudge-queue", auth=False)
        self.assertEqual(status, 401)
        status, _headers, body = self.request("/api/nudge-queue", auth="Bearer " + self.token)
        self.assertEqual(status, 200, body)
        pending = json.loads(body)["pending"]
        self.assertEqual(pending[0]["id"], "W-9")
        observed = pending[0]["at"]
        status, _headers, body = self.request(
            "/api/nudge-queue",
            method="POST",
            data=json.dumps({"acks": [{"id": "W-9", "at": "1999-01-01T00:00:00Z"}]}).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(json.loads(body)["acked"], [])
        status, _headers, body = self.request(
            "/api/nudge-queue",
            method="POST",
            data=json.dumps({"acks": [observed and "W-9"]}).encode(),
            auth="Bearer " + self.token,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["pending"], [])
        data["waiting_on"][0]["links"] = [{
            "kind": "draft",
            "url": "https://outlook.office.com/mail/drafts/sample",
        }]
        ready, _counts, _jarvis = render.render_main(data, fresh_state(), today=dt.date(2026, 11, 30))
        self.assertIn("Draft ready", ready)
        self.assertIn('href="https://outlook.office.com/mail/drafts/sample"', ready)
        self.assertNotIn("Draft nudge", ready)
        self.assertNotIn("\u2014", "Draft nudge Queued Draft ready Today's brief Nothing outstanding")

    def test_money_owed_keeps_only_3dm_and_fifi4(self):
        payload = self._base()
        payload["money_owed"] = [
            {"id": "MO-3", "who": "Harbor client", "business": "3dm", "ref": "INV-3", "amount": "100.00", "currency": "USD", "due": "2026-10-01", "days_overdue": 10, "url": "https://example.com/inv-3"},
            {"id": "MO-1", "who": "Later harbor", "business": "3D Maritime", "ref": "INV-1", "amount": 25, "currency": "USD", "due": "2026-11-01", "days_overdue": 2, "url": "https://example.com/inv-1"},
            {"id": "MO-F", "who": "FiFi client", "business": "FiFi4", "ref": "INV-F", "amount": "40.00", "currency": "USD", "due": "2026-09-01", "days_overdue": 40, "url": "https://example.com/inv-f"},
            {"id": "MO-E", "who": "Echandia client", "business": "echandia", "ref": "INV-E", "amount": "999.00", "currency": "USD", "due": "2026-01-01", "days_overdue": 90, "url": "https://example.com/inv-e"},
            {"id": "MO-T", "who": "Trustara hold", "business": "Trustara", "ref": "TRD-1", "amount": "500.00", "currency": "EUR", "due": "2026-01-01", "days_overdue": 80, "url": "https://example.com/trd"},
            {"id": "MO-R", "who": "TRD side", "business": "TRD", "ref": "TRD-2", "amount": "12.00", "currency": "CAD", "due": "", "days_overdue": 1, "url": ""},
        ]
        status, _headers, body = self._ingest(payload)
        self.assertEqual(status, 200, body)
        stored = json.load(open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8"))
        kept = [row["business"] for row in stored["money_owed"]]
        self.assertEqual(kept, ["3dm", "3D Maritime", "FiFi4"])
        self.assertNotIn("echandia", [str(row.get("business")).lower() for row in stored["money_owed"]])
        status, _headers, page = self.request("/")
        text = page.decode()
        owed = text.split('id="money-owed"', 1)[1].split("</section>", 1)[0]
        self.assertLess(owed.find("Harbor client"), owed.find("Later harbor"))
        self.assertIn("3D Maritime", owed)
        self.assertIn("FiFi4", owed)
        self.assertIn('data-business="3dm"', owed)
        self.assertIn('data-business="fifi4"', owed)
        self.assertIn("3D Maritime USD 125.00", owed)
        self.assertIn("FiFi4 USD 40.00", owed)
        expected_fifi = (dt.datetime.now(PT).date() - dt.date(2026, 9, 1)).days
        self.assertEqual(owed.count(f"{expected_fifi}d overdue"), 1)
        self.assertNotIn("40d overdue", owed)
        self.assertIn("Due Tue Sep 1", owed)
        self.assertNotIn("USD 165.00", owed)
        self.assertNotIn("Echandia client", owed)
        self.assertNotIn("Trustara hold", owed)
        self.assertNotIn("TRD side", owed)
        self.assertIn("read-only", owed)
        self.assertNotIn("\u2014", owed)
        empty = self._base()
        empty["money_owed"] = [
            {"id": "MO-E2", "who": "Should vanish", "business": "echandia", "ref": "", "amount": "1", "currency": "USD", "due": "", "days_overdue": 3, "url": ""},
        ]
        status, _headers, body = self._ingest(empty)
        self.assertEqual(status, 200, body)
        stored = json.load(open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8"))
        self.assertEqual(stored["money_owed"], [])
        status, _headers, page = self.request("/")
        text = page.decode()
        self.assertNotIn("Nothing outstanding", text)
        self.assertIn("unverified", text.lower())
        self.assertNotIn("Should vanish", text)
        absent = render.money_owed_html(self._base(), dt.date(2026, 11, 30))
        self.assertIn("unknown", absent.lower())
        self.assertIn("3D Maritime and FiFi4 only", absent)
        self.assertNotIn("Nothing outstanding", absent)


if __name__ == "__main__":
    unittest.main()


class BoardCleanupTests(unittest.TestCase):
    TODAY = dt.date(2026, 12, 11)

    def _data(self, items, numbers=None):
        return {
            "items": items,
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
            "jarvis": {"numbers": numbers or []},
        }

    def _task(self, tid, title, **extra):
        row = {"id": tid, "title": title, "area": "Echandia", "business": "echandia", "kind": "task",
               "section": "open", "due": "", "done": False, "links": []}
        row.update(extra)
        return row

    def test_schedule_delegate_delete_fold_and_old_delete_rows_hide(self):
        items = [
            self._task("A", "Do it now", important=True, due="2026-12-11"),
            self._task("B", "Plan it later", important=True, due="2026-12-30"),
            self._task("C", "Old drop", quadrant="delete", due="2026-10-01"),
            self._task("D", "Recent drop", quadrant="delete", due="2026-11-30"),
            self._task("E", "Undated drop", section="watch"),
        ]
        html, _counts, _jarvis = render.render_main(self._data(items), fresh_state(), today=self.TODAY)
        self.assertIn('<section class="quad q-do_now" id="quadrant-do_now">', html)
        self.assertIn('<details class="keep quad q-schedule" id="quadrant-schedule">', html)
        self.assertIn('<details class="keep quad q-delete" id="quadrant-delete">', html)
        self.assertNotIn("Old drop", html)
        self.assertIn("Recent drop", html)
        self.assertIn("Undated drop", html)
        self.assertIn("1 item more than 30 days past due is not shown", html)
        from actions import apply
        state = fresh_state()
        apply(state, "todo/quadrant", {"id": "C", "quadrant": "delete"}, "2026-12-11T00:00:00Z")
        moved, _counts, _jarvis = render.render_main(self._data(items), state, today=self.TODAY)
        self.assertIn("Old drop", moved)

    def test_do_now_tile_matches_the_list(self):
        items = [
            self._task("A", "Do it now", important=True, due="2026-12-11"),
            self._task("B", "Also now", important=True, due="2026-12-10"),
            self._task("W", "Waiting row", important=True, due="2026-12-10", section="waiting"),
            self._task("S", "Snoozed row", important=True, due="2026-12-10"),
        ]
        state = fresh_state()
        state["todos"]["S"] = {"snooze": "2026-12-20"}
        numbers = [{"label": "Do now open", "value": "15", "sub": "240 schedule, 13 delegate, 18 delete"},
                   {"label": "Overdue tasks", "value": "67"}]
        html, counts, jarvis = render.render_main(self._data(items, numbers), state, today=self.TODAY)
        self.assertIn('<h2>Do now <small>2</small></h2>', html)
        self.assertIn('<div class="nv">2</div>', jarvis)
        self.assertIn("0 schedule, 0 delegate, 0 delete", jarvis)
        self.assertNotIn(">15<", jarvis)
        self.assertIn('<div class="nv">67</div>', jarvis)
        self.assertTrue(counts.startswith("2 now"))

    def test_one_filter_row_and_one_tag_per_card(self):
        items = [
            self._task("A", "Echandia row", important=True, due="2026-12-11",
                       source={"kind": "todoist", "url": "https://app.todoist.com/app/task/x1"},
                       links=[{"kind": "web", "href": "https://app.todoist.com/app/task/x1", "label": "Todoist"}]),
            self._task("B", "Mixed row", important=True, due="2026-12-11", area="Personal", business="3dm"),
        ]
        page = render.fill(open(os.path.join(ROOT, "app.html"), encoding="utf-8").read(),
                           self._data(items), fresh_state(), today=self.TODAY)
        self.assertIn('id="biz"', page)
        self.assertNotIn('id="chips"', page)
        row = page.split('data-id="A"', 1)[1].split("</li>", 1)[0]
        self.assertEqual(row.count(">Echandia</span>"), 1)
        self.assertEqual(row.count("app.todoist.com/app/task/x1"), 1)
        mixed = page.split('data-id="B"', 1)[1].split("</li>", 1)[0]
        self.assertIn(">Personal</span>", mixed)
        self.assertIn(">3D Maritime</span>", mixed)
        linked = render.fill(open(os.path.join(ROOT, "app.html"), encoding="utf-8").read(),
                             self._data(items), fresh_state(), area="FiFi4", today=self.TODAY)
        self.assertIn('class="chip on" data-area="FiFi4"', linked)
        self.assertIn(">Show all</a>", linked)

    def test_note_shows_first_step_and_opens_to_every_step(self):
        note = ("From Reminders: ENA 1. Confirm the one-month notice mechanic. "
                "2. Ring-fence the invoices. 3. Serve notice on petition receipt.")
        html = render.note_html(note)
        summary = html.split("</summary>", 1)[0]
        self.assertIn("1. Confirm the one-month notice mechanic.", summary)
        self.assertNotIn("Ring-fence", summary)
        self.assertNotIn("From Reminders", html)
        self.assertIn("<p>2. Ring-fence the invoices.</p>", html)
        self.assertIn("<p>3. Serve notice on petition receipt.</p>", html)
        self.assertIn('<div class="note"><span class="noteline">Short note</span></div>', render.note_html("Short note"))
        self.assertEqual(render.note_html(""), "")

