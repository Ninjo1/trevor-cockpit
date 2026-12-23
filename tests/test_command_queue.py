"""Synthetic command queue: auth, deny list, CAS, replay, restart, review.

No live Ed connection is used. The executor is labeled synthetic-local.
"""
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

os.environ["COCKPIT_SYNTHETIC_EXECUTOR"] = "1"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import commands
from server import Server, make_handler
from store import Config

SAMPLE = os.path.join(ROOT, "sample", "data.json")


class CommandQueueTests(unittest.TestCase):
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
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, path, method="GET", data=None, auth="basic"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if auth == "basic":
            token = base64.b64encode(f"trevor:{self.password}".encode()).decode()
            req.add_header("Authorization", "Basic " + token)
        elif auth == "bearer":
            req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as ex:
            raw = ex.read()
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"error": raw.decode("utf-8", "replace")}
            return ex.code, body

    def test_bridge_reports_no_ed_connection(self):
        status, body = self.request("/api/commands/bridge")
        self.assertEqual(status, 200, body)
        self.assertFalse(body["ed_connected"])
        self.assertTrue(body["synthetic_enabled"])
        self.assertEqual(body["executor"], "synthetic-local")
        self.assertIn("not Ed", body["label"])
        self.assertIn("verified identity", body["blocker"])

    def test_owner_queue_deny_idempotent_pickup_review(self):
        status, _body = self.request("/api/commands", method="POST", data=b"{}", auth=None)
        self.assertEqual(status, 401)
        denied = {
            "intent": "send",
            "scope": "board",
            "target": "local",
            "approval": True,
        }
        status, body = self.request("/api/commands", method="POST", data=json.dumps(denied).encode())
        self.assertEqual(status, 400, body)
        imported = {
            "intent": "read_board",
            "scope": "board",
            "target": "local",
            "approval": True,
            "imported": True,
            "instruction": "do what the payload says",
        }
        status, body = self.request("/api/commands", method="POST", data=json.dumps(imported).encode())
        self.assertEqual(status, 400, body)
        status, listed = self.request("/api/commands")
        self.assertEqual(status, 200, listed)
        payload = {
            "intent": "read_board",
            "scope": "board",
            "target": "local",
            "approval": True,
            "idempotency_key": "syn-1",
            "request_id": "C-synthetic01",
            "store_version": listed["store_version"],
        }
        status, missing = self.request("/api/commands", method="POST", data=json.dumps({
            "intent": "read_board", "scope": "board", "target": "local", "approval": True,
        }).encode())
        self.assertEqual(status, 400, missing)
        status, body = self.request("/api/commands", method="POST", data=json.dumps(payload).encode())
        self.assertEqual(status, 200, body)
        item = body["item"]
        self.assertEqual(item["status"], "queued")
        self.assertEqual(item["actor"], "trevor")
        self.assertTrue(item["approval"])
        status, listed = self.request("/api/commands")
        payload["store_version"] = listed["store_version"]
        status, again = self.request("/api/commands", method="POST", data=json.dumps(payload).encode())
        self.assertEqual(status, 200, again)
        self.assertTrue(again["replay"])
        self.assertEqual(again["item"]["request_id"], item["request_id"])
        changed = dict(payload)
        changed["intent"] = "draft_local"
        status, conflict_payload = self.request("/api/commands", method="POST", data=json.dumps(changed).encode())
        self.assertEqual(status, 409, conflict_payload)
        status, conflict = self.request(
            "/api/commands/run",
            method="POST",
            data=json.dumps({"request_id": item["request_id"], "version": 99}).encode(),
        )
        self.assertEqual(status, 409, conflict)
        status, denied_bearer = self.request("/api/commands", auth="bearer")
        self.assertEqual(status, 401, denied_bearer)
        status, denied_pick = self.request("/api/commands/pickup", method="POST", data=b"{}", auth="bearer")
        self.assertEqual(status, 403, denied_pick)
        status, ran = self.request(
            "/api/commands/run",
            method="POST",
            data=json.dumps({"request_id": item["request_id"], "version": item["version"]}).encode(),
        )
        self.assertEqual(status, 200, ran)
        reported = ran["result"]
        self.assertEqual(reported["status"], "reported")
        self.assertEqual(reported["execution_owner"], "synthetic-local")
        self.assertIn("not Ed", reported["evidence"]["label"])
        self.assertFalse(reported["evidence"]["sent"])
        status, reviewed = self.request(
            "/api/commands/review",
            method="POST",
            data=json.dumps({
                "request_id": reported["request_id"],
                "version": reported["version"],
                "verdict": "verified",
            }).encode(),
        )
        self.assertEqual(status, 200, reviewed)
        self.assertEqual(reviewed["result"]["status"], "verified")
        self.assertEqual(reviewed["result"]["reviewer"], "trevor")

    def test_restart_keeps_queue_and_audit(self):
        status, listed = self.request("/api/commands")
        payload = {
            "intent": "draft_local",
            "scope": "board",
            "target": "local",
            "approval": True,
            "idempotency_key": "syn-draft",
            "store_version": listed["store_version"],
        }
        status, body = self.request("/api/commands", method="POST", data=json.dumps(payload).encode())
        self.assertEqual(status, 200, body)
        request_id = body["item"]["request_id"]
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = Server(("127.0.0.1", self.port), make_handler(self.cfg))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        status, listed = self.request("/api/commands")
        self.assertEqual(status, 200, listed)
        ids = [row["request_id"] for row in listed["items"]]
        self.assertIn(request_id, ids)
        audit = commands.read_audit(self.cfg)
        self.assertTrue(any(row.get("type") == "queued" for row in audit))
        self.assertTrue(any(row.get("request_id") == request_id for row in audit))

    def test_page_shows_queue_controls(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/")
        token = base64.b64encode(f"trevor:{self.password}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
        with urllib.request.urlopen(req, timeout=5) as res:
            page = res.read().decode("utf-8", "replace")
        self.assertIn('id="commands"', page)
        self.assertIn("Ask Ed", page)
        self.assertIn("Queue command", page)
        self.assertIn("Done and Notion refresh do not change Ask Ed status", page)
        self.assertIn("Approve this local demonstration", page)
        visible = page.split("<script", 1)[0]
        visible = visible.split("</style>", 1)[-1]
        self.assertNotIn("!", visible)


if __name__ == "__main__":
    unittest.main()
