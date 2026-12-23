"""Filter markup, local nudge restart, and the disabled Ed claim contract."""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
import base64

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import ed_claim
import render
from server import Server, make_handler
from store import Config, fresh_state

SAMPLE = os.path.join(ROOT, "sample", "data.json")


class FilterAndContractTests(unittest.TestCase):
    def test_group_headers_and_counts_markup_exist_for_client_filter(self):
        data = json.load(open(SAMPLE, encoding="utf-8"))
        page, counts, _jarvis = render.render_main(data, fresh_state())
        self.assertIn('h3 class="ah', page)
        self.assertIn('id="quadrant-do_now"', page)
        self.assertIn("now,", counts)
        script = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn("small.dataset.total", script)
        self.assertIn("head.hidden", script)
        self.assertIn(":focus-visible", script)

    def test_ed_contract_rejects_owner_ingest_and_synthetic(self):
        assigned = {
            "request_id": "C-synthetic01",
            "intent": "read_board",
            "scope": "board",
            "status": "queued",
        }
        payload = {
            "request_id": "C-synthetic01",
            "actor": "ed",
            "intent": "read_board",
            "scope": "board",
            "receipt": {"kind": "synthetic_read", "sent": False},
        }
        for auth_kind, actor in (
            ("owner-session", "trevor"),
            ("ingest-bearer", "ingest"),
            ("synthetic", "synthetic-local"),
        ):
            with self.assertRaises(ed_claim.ClaimError) as caught:
                ed_claim.validate_claim(assigned, payload, actor, auth_kind)
            self.assertEqual(caught.exception.status, 403)
        claimed = ed_claim.validate_claim(assigned, payload, "ed", "ed-independent")
        self.assertEqual(claimed["request_id"], "C-synthetic01")
        first = ed_claim.validate_receipt(assigned, payload, "ed", "ed-independent")
        replay = ed_claim.validate_receipt(assigned, payload, "ed", "ed-independent", first)
        self.assertTrue(replay["replay"])
        changed = dict(payload)
        changed["receipt"] = {"kind": "synthetic_read", "sent": False, "note": "changed"}
        with self.assertRaises(ed_claim.ClaimError) as caught:
            ed_claim.validate_receipt(assigned, changed, "ed", "ed-independent", first)
        self.assertEqual(caught.exception.status, 409)
        wrong = dict(payload)
        wrong["intent"] = "draft_local"
        with self.assertRaises(ed_claim.ClaimError):
            ed_claim.validate_claim(assigned, wrong, "ed", "ed-independent")
        self.assertFalse(ed_claim.CONTRACT["enabled"])
        self.assertIsNone(ed_claim.CONTRACT["route"])


class RestartNudgeTests(unittest.TestCase):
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

    def request(self, path, method="GET", data=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        token = base64.b64encode(f"trevor:{self.password}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.read()

    def test_nudge_queue_survives_restart_and_does_not_send(self):
        status, _body = self.request("/api/nudge", method="POST", data=json.dumps({"id": "S-wait-1"}).encode())
        self.assertEqual(status, 200)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = Server(("127.0.0.1", self.port), make_handler(self.cfg))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        status, page = self.request("/")
        self.assertEqual(status, 200)
        text = page.decode("utf-8", "replace")
        self.assertIn(">Queued<", text)
        self.assertNotIn("Draft nudge", text.split("Sample: waiting on a reply from Demo Person", 1)[-1][:800])
        state = json.load(open(os.path.join(self.tmp.name, "state.json"), encoding="utf-8"))
        self.assertIn("S-wait-1", state.get("nudge_queue") or {})
        source = open(os.path.join(ROOT, "nudge.py"), encoding="utf-8").read()
        self.assertNotIn("smtplib", source)
        self.assertIn("never sends mail", source)

    def test_ed_claim_route_is_not_enabled(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/commands/ed-claim", method="POST", data=b"{}")
        token = base64.b64encode(f"trevor:{self.password}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
        req.add_header("Content-Type", "application/json")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("ed claim route should not exist")
        except Exception as ex:
            self.assertIn("404", str(ex))


if __name__ == "__main__":
    unittest.main()
