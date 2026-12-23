"""Review-gap coverage for feed truth, last-good snapshots, and Pacific offsets.

All fixtures are synthetic.
"""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import health
import render
from server import Server, make_handler
from store import Config
from validate import validate_data

PT = ZoneInfo("America/Vancouver")
SAMPLE = os.path.join(ROOT, "sample", "data.json")


def complete_feed(stamp="2026-12-23T17:00:00Z", row_count=0, **extra):
    feed = {
        "status": "fresh",
        "verified": True,
        "scope": ["3dm", "fifi4"],
        "expected_accounts": ["3dm", "fifi4"],
        "checked_accounts": ["3dm", "fifi4"],
        "expected_pages": 2,
        "checked_pages": 2,
        "rejected_rows": 0,
        "row_count": row_count,
        "last_attempt_at": stamp,
        "last_complete_at": stamp,
        "checked_at": stamp,
    }
    feed.update(extra)
    return feed


def base_payload(**extra):
    data = {
        "items": [],
        "calendar": [],
        "restaurants": {"city": "", "as_of": "", "eat": [], "delivery": []},
        "money_owed": [],
    }
    data.update(extra)
    return data


class TimezoneRuntimeTests(unittest.TestCase):
    def test_vancouver_2026_offsets_from_runtime_zoneinfo(self):
        january = dt.datetime(2026, 1, 15, 12, tzinfo=dt.timezone.utc).astimezone(PT)
        july = dt.datetime(2026, 7, 1, 12, tzinfo=dt.timezone.utc).astimezone(PT)
        after = dt.datetime(2026, 12, 23, 12, tzinfo=dt.timezone.utc).astimezone(PT)
        self.assertEqual(january.utcoffset(), dt.timedelta(hours=-8))
        self.assertEqual(july.utcoffset(), dt.timedelta(hours=-7))
        self.assertEqual(after.utcoffset(), dt.timedelta(hours=-7))
        self.assertEqual(after.tzname(), "MST")


class FeedGapTests(unittest.TestCase):
    def test_future_timestamp_is_not_fresh_or_verified(self):
        now = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)
        row = health.classify_row({
            "id": "money_owed",
            "status": "fresh",
            "verified": True,
            "checked_at": "2026-12-24T18:00:00Z",
        }, now)
        self.assertEqual(row["status"], "unknown")
        self.assertFalse(row["verified"])
        self.assertTrue(row["future"])
        self.assertLess(row["hours_old"], 0)

    def test_future_timestamp_is_rejected_on_ingest_validation(self):
        payload = base_payload(feeds={"money_owed": complete_feed("2099-01-01T00:00:00Z")})
        with self.assertRaises(ValueError):
            validate_data(payload)

    def test_zero_without_coverage_is_not_verified(self):
        now = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)
        data = base_payload(feeds={"money_owed": {
            "status": "fresh",
            "verified": True,
            "checked_at": "2026-12-23T17:00:00Z",
        }})
        html = render.money_owed_html(data, dt.date(2026, 12, 23), now=now)
        self.assertNotIn("Nothing outstanding", html)
        self.assertFalse(health.money_feed_state(data, now)["verified_zero"])

    def test_partial_pages_are_not_complete(self):
        now = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)
        data = base_payload(feeds={"money_owed": complete_feed(checked_pages=1)})
        state = health.money_feed_state(data, now)
        self.assertFalse(state["coverage"]["complete"])
        self.assertIn("pages", state["coverage"]["reasons"])
        html = render.money_owed_html(data, dt.date(2026, 12, 23), now=now)
        self.assertIn("Coverage incomplete", html)
        self.assertNotIn("Nothing outstanding", html)

    def test_unknown_amount_and_currency_are_labeled(self):
        data = base_payload()
        data["money_owed"] = [{
            "id": "SYN-MO-U",
            "who": "Sample Client",
            "business": "3dm",
            "ref": "SYN-U",
            "amount": "",
            "currency": "",
            "due": "2026-12-20",
            "url": "https://example.com/syn-u",
        }]
        html = render.money_owed_html(data, dt.date(2026, 12, 23))
        self.assertIn("amount unknown", html)
        self.assertIn("currency unknown", html)
        self.assertNotIn("0.00", html)


class IngestPreserveTests(unittest.TestCase):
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

    def _ingest(self, payload, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/ingest",
            data=body,
            method="POST",
        )
        req.add_header("Authorization", "Bearer test-token")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def _stored(self):
        with open(os.path.join(self.tmp.name, "data.json"), encoding="utf-8") as handle:
            return json.load(handle)

    def test_duplicate_and_invalid_rows_are_rejected(self):
        good = base_payload(
            money_owed=[{
                "id": "SYN-MO-1",
                "who": "Sample Client",
                "business": "3dm",
                "amount": "10.00",
                "currency": "USD",
            }],
            feeds={"money_owed": complete_feed(row_count=1)},
        )
        status, body = self._ingest(good)
        self.assertEqual(status, 200, body)
        dup = base_payload(money_owed=[
            {"id": "SYN-MO-1", "who": "A", "business": "3dm", "amount": "1", "currency": "USD"},
            {"id": "SYN-MO-1", "who": "B", "business": "fifi4", "amount": "2", "currency": "USD"},
        ])
        status, body = self._ingest(dup)
        self.assertEqual(status, 400, body)
        stored = self._stored()
        self.assertEqual(stored["money_owed"][0]["id"], "SYN-MO-1")
        bad = base_payload(money_owed=[{"who": "No id", "business": "3dm"}])
        status, body = self._ingest(bad)
        self.assertEqual(status, 400, body)
        self.assertEqual(self._stored()["money_owed"][0]["id"], "SYN-MO-1")

    def test_failed_ingest_keeps_last_good(self):
        good = base_payload(
            money_owed=[{
                "id": "SYN-MO-2",
                "who": "Sample Client",
                "business": "fifi4",
                "amount": "12.00",
                "currency": "USD",
            }],
            feeds={"money_owed": complete_feed(row_count=1)},
        )
        self.assertEqual(self._ingest(good)[0], 200)
        status, _body = self._ingest(None, raw=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(self._stored()["money_owed"][0]["id"], "SYN-MO-2")

    def test_partial_import_preserves_last_good_snapshot(self):
        good = base_payload(
            money_owed=[{
                "id": "SYN-MO-3",
                "who": "Sample Client",
                "business": "3dm",
                "amount": "15.00",
                "currency": "USD",
            }],
            feeds={"money_owed": complete_feed(row_count=1)},
        )
        self.assertEqual(self._ingest(good)[0], 200)
        partial = base_payload(
            money_owed=[],
            feeds={"money_owed": complete_feed(checked_pages=1, row_count=0, verified=False, status="fresh")},
        )
        status, body = self._ingest(partial)
        self.assertEqual(status, 200, body)
        stored = self._stored()
        self.assertEqual(stored["money_owed"][0]["id"], "SYN-MO-3")
        self.assertTrue(stored["feeds"]["money_owed"].get("preserved_last_good"))
        self.assertFalse(stored["feeds"]["money_owed"].get("verified"))


if __name__ == "__main__":
    unittest.main()
