"""Pacific age math, truthful Money owed feeds, and source health.

All names, amounts, and ids in this file are synthetic.
"""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import dates
import health
import render
from server import Server, make_handler
from store import Config, fresh_state
from validate import validate_data

PT = ZoneInfo("America/Vancouver")
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sprint1_synthetic.json")
SAMPLE = os.path.join(ROOT, "sample", "data.json")


def visible(page):
    import re
    text = re.sub(r"<script[\s\S]*?</script>", " ", page, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return text


class DateMathTests(unittest.TestCase):
    def test_date_only_is_pacific_calendar_day_not_utc_midnight(self):
        self.assertEqual(dates.calendar_day("2026-12-23"), dt.date(2026, 12, 23))
        utc_midnight = dt.datetime(2026, 12, 23, 0, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(utc_midnight.astimezone(PT).date(), dt.date(2026, 12, 22))
        self.assertNotEqual(dates.calendar_day("2026-12-23"), utc_midnight.astimezone(PT).date())

    def test_iso_timestamp_converts_to_pacific_day(self):
        self.assertEqual(dates.calendar_day("2026-12-23T07:30:00Z"), dt.date(2026, 12, 23))
        self.assertEqual(dates.calendar_day("2026-12-23T06:30:00Z"), dt.date(2026, 12, 22))
        self.assertEqual(dates.calendar_day("2026-12-22T23:30:00-07:00"), dt.date(2026, 12, 22))

    def test_pacific_today_boundary(self):
        before = dt.datetime(2026, 12, 23, 6, 30, tzinfo=dt.timezone.utc)
        after = dt.datetime(2026, 12, 23, 7, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(dates.pacific_today(before), dt.date(2026, 12, 22))
        self.assertEqual(dates.pacific_today(after), dt.date(2026, 12, 23))

    def test_invalid_and_missing_dates_are_safe(self):
        self.assertIsNone(dates.calendar_day(""))
        self.assertIsNone(dates.calendar_day(None))
        self.assertIsNone(dates.calendar_day("yesterday"))
        self.assertIsNone(dates.waiting_days("not-a-date", dt.date(2026, 12, 23)))
        self.assertIsNone(dates.overdue_days("nope", dt.date(2026, 12, 23)))
        self.assertEqual(render.due_badge("nope", dt.date(2026, 12, 23)), "")


class WaitingAgeTests(unittest.TestCase):
    def test_stale_days_waiting_cannot_contradict_since(self):
        data = json.load(open(FIXTURE, encoding="utf-8"))
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), today=dt.date(2026, 12, 23),
            now=dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc),
        )
        row = html.split("Synthetic reply on the demo note", 1)[1].split("</li>", 1)[0]
        self.assertIn("1d waiting", row)
        self.assertIn("since 2026-12-22", row)
        self.assertNotIn("54d waiting", row)
        self.assertNotIn("54d waiting", html)

    def test_iso_since_uses_pacific_day(self):
        data = json.load(open(FIXTURE, encoding="utf-8"))
        data["waiting_on"][0]["since"] = "2026-12-23T06:30:00Z"
        data["waiting_on"][0]["days_waiting"] = 54
        html, _counts, _jarvis = render.render_main(
            data, fresh_state(), today=dt.date(2026, 12, 23),
        )
        row = html.split("Synthetic reply on the demo note", 1)[1].split("</li>", 1)[0]
        self.assertIn("1d waiting", row)
        self.assertIn("since 2026-12-22", row)
        self.assertNotIn("54d waiting", html)


class DueDateTests(unittest.TestCase):
    def test_due_badge_and_quadrant_use_pacific_day(self):
        today = dt.date(2026, 12, 23)
        self.assertIn("Today", render.due_badge("2026-12-23", today))
        self.assertIn("1d overdue", render.due_badge("2026-12-22", today))
        self.assertIn("Today", render.due_badge("2026-12-23T07:30:00Z", today))
        self.assertIn("1d overdue", render.due_badge("2026-12-23T06:30:00Z", today))
        reason = render.quadrant_reason(
            {"important": True, "due": "2026-12-23T06:30:00Z", "section": "open"},
            today,
        )
        self.assertIn("overdue 1 day", reason)

    def test_live_render_uses_pacific_today_when_location_is_amsterdam(self):
        data = json.load(open(FIXTURE, encoding="utf-8"))
        now = dt.datetime(2026, 12, 23, 6, 30, tzinfo=dt.timezone.utc)
        html, _counts, _jarvis = render.render_main(data, fresh_state(), now=now)
        task = html.split("Synthetic task due on the Pacific date", 1)[1].split("</li>", 1)[0]
        self.assertIn("Tomorrow", task)
        self.assertNotIn(">Today<", task)


class MoneyFeedTests(unittest.TestCase):
    def _empty(self, **feed):
        data = {
            "items": [],
            "calendar": [],
            "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
            "money_owed": [],
        }
        data.update(feed)
        return data

    def test_empty_list_without_metadata_is_unverified(self):
        html = render.money_owed_html(self._empty(), dt.date(2026, 12, 23))
        self.assertNotIn("Nothing outstanding", html)
        self.assertIn("unverified", html.lower())
        self.assertIn("not a verified zero", html.lower())

    def test_stale_empty_feed_is_not_a_verified_zero(self):
        data = self._empty(feeds={"money_owed": {
            "status": "stale",
            "checked_at": "2026-12-20T18:00:00Z",
            "verified": True,
        }})
        html = render.money_owed_html(
            data, dt.date(2026, 12, 23),
            now=dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc),
        )
        self.assertNotIn("Nothing outstanding", html)
        self.assertIn("stale", html.lower())
        self.assertIn("not a verified zero", html.lower())

    def test_missing_key_shows_unknown_panel(self):
        data = self._empty()
        del data["money_owed"]
        html = render.money_owed_html(data, dt.date(2026, 12, 23))
        self.assertIn('id="money-owed"', html)
        self.assertIn("unknown", html.lower())
        self.assertIn("3D Maritime and FiFi4 only", html)
        self.assertNotIn("Nothing outstanding", html)
        state = health.money_feed_state(data)
        self.assertEqual(state["status"], "unknown")
        self.assertFalse(state["verified_zero"])

    def test_verified_fresh_empty_feed_can_show_zero(self):
        now = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)
        data = self._empty(feeds={"money_owed": {
            "status": "fresh",
            "checked_at": "2026-12-23T17:00:00Z",
            "verified": True,
            "scope": ["3dm", "fifi4"],
            "expected_accounts": ["3dm", "fifi4"],
            "checked_accounts": ["3dm", "fifi4"],
            "expected_pages": 2,
            "checked_pages": 2,
            "rejected_rows": 0,
            "row_count": 0,
            "last_attempt_at": "2026-12-23T17:00:00Z",
            "last_complete_at": "2026-12-23T17:00:00Z",
        }})
        html = render.money_owed_html(data, dt.date(2026, 12, 23), now=now)
        self.assertIn("Nothing outstanding for 3D Maritime and FiFi4", html)
        self.assertIn("Verified zero outstanding for 3D Maritime and FiFi4 only", html)
        self.assertIn("PT", html)
        self.assertIn("Echandia, Trustara, TRD", html)

    def test_error_feed_is_explicit(self):
        data = self._empty(feeds={"money_owed": {
            "status": "error",
            "checked_at": "2026-12-23T17:00:00Z",
        }})
        html = render.money_owed_html(
            data, dt.date(2026, 12, 23),
            now=dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc),
        )
        self.assertIn("error", html.lower())
        self.assertNotIn("Nothing outstanding", html)

    def test_overdue_ignores_stale_payload_counter(self):
        data = self._empty()
        data["money_owed"] = [{
            "id": "SYN-MO-1",
            "who": "Sample Client",
            "business": "3dm",
            "ref": "SYN-1",
            "amount": "10.00",
            "currency": "USD",
            "due": "2026-12-20",
            "days_overdue": 99,
            "url": "https://example.com/syn-1",
        }]
        html = render.money_owed_html(data, dt.date(2026, 12, 23))
        self.assertIn("3d overdue", html)
        self.assertNotIn("99d overdue", html)


class SourceHealthTests(unittest.TestCase):
    def test_health_section_is_separate_from_clocks(self):
        data = json.load(open(FIXTURE, encoding="utf-8"))
        data["source_health"] = [
            {"id": "todoist", "label": "Todoist", "status": "fresh", "checked_at": "2026-12-23T16:00:00Z"},
            {"id": "email", "label": "Email", "status": "stale", "checked_at": "2026-12-21T16:00:00Z"},
            {"id": "calendar", "label": "Calendar", "status": "missing"},
        ]
        page = render.fill(
            open(os.path.join(ROOT, "app.html"), encoding="utf-8").read(),
            data, fresh_state(), today=dt.date(2026, 12, 23),
            now=dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc),
            last_ingest={"at": "2026-12-23T17:30:00Z", "generated_at": data["generated_at"]},
        )
        self.assertIn('id="clocks"', page)
        self.assertIn('id="source-health"', page)
        self.assertIn("Vancouver", page)
        self.assertIn("Amsterdam", page)
        clocks = page.split('id="clocks"', 1)[1].split("</header>", 1)[0]
        self.assertNotIn("Source health", clocks)
        self.assertNotIn("Todoist", clocks)
        health_html = page.split('id="source-health"', 1)[1].split("</section>", 1)[0]
        self.assertIn("fresh", health_html)
        self.assertIn("stale", health_html)
        self.assertIn("missing", health_html)
        self.assertIn("PT", health_html)
        self.assertIn("Board data", health_html)
        self.assertIn("Last ingest", health_html)
        self.assertIn("separate from the clocks", health_html)
        asof = page.split('id="asof"', 1)[1].split("</p>", 1)[0]
        self.assertIn("Data as of", asof)
        self.assertNotIn("Clock times", asof)
        self.assertNotIn("!", visible(page))

    def test_omitted_source_health_is_unknown_and_ingest_still_valid(self):
        data = json.load(open(SAMPLE, encoding="utf-8"))
        validate_data(data)
        page = render.fill(
            open(os.path.join(ROOT, "app.html"), encoding="utf-8").read(),
            data, fresh_state(),
        )
        health_html = page.split('id="source-health"', 1)[1].split("</section>", 1)[0]
        self.assertIn("unknown", health_html)
        self.assertIn("Named sources", health_html)


class IngestCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            data_dir=self.tmp.name,
            password="test-pass",
            user="trevor",
            ingest_token="test-token",
            sample_path=SAMPLE,
        )
        self.httpd = Server(("127.0.0.1", 0), make_handler(self.cfg))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _ingest(self, payload):
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/ingest",
            data=json.dumps(payload).encode(),
            method="POST",
        )
        req.add_header("Authorization", "Bearer test-token")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read())

    def test_old_payload_without_feed_metadata_is_accepted(self):
        payload = json.load(open(SAMPLE, encoding="utf-8"))
        validate_data(payload)
        status, body = self._ingest(payload)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_iso_due_and_waiting_since_are_accepted(self):
        payload = json.load(open(FIXTURE, encoding="utf-8"))
        validate_data(payload)
        status, body = self._ingest(payload)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_api_data_includes_source_health_snapshot(self):
        import base64
        import urllib.request
        payload = json.load(open(FIXTURE, encoding="utf-8"))
        self._ingest(payload)
        token = base64.b64encode(b"trevor:test-pass").decode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/data")
        req.add_header("Authorization", "Basic " + token)
        with urllib.request.urlopen(req, timeout=5) as res:
            body = json.loads(res.read())
        self.assertIn("source_health", body)
        self.assertEqual(body["source_health"]["zone"], "America/Vancouver")
        self.assertFalse(body["source_health"]["money_owed"]["verified_zero"])
        self.assertEqual(body["source_health"]["money_owed"]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
