"""Fail-closed audit history, layout regressions, and sandbox write/network audit."""
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
import sys

sys.path.insert(0, ROOT)

import commands
from store import Config

SAMPLE = os.path.join(ROOT, "sample", "data.json")
SKIP_DIRS = {".git", "__pycache__", "var", "scratch", "backups"}
NETWORK_OK = {
    "weather.py": ("open-meteo", "urllib.request"),
    "fxrates.py": ("bankofcanada.ca", "frankfurter.app", "urllib.request"),
}


class AuditFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(
            data_dir=self.tmp.name,
            password="test-pass",
            user="trevor",
            ingest_token="test-token",
            sample_path=SAMPLE,
        )
        os.environ["COCKPIT_SYNTHETIC_EXECUTOR"] = "1"
        commands._CRASH_AFTER = None

    def tearDown(self):
        commands._CRASH_AFTER = None
        self.tmp.cleanup()

    def _queue(self, request_id):
        listed = commands.list_commands(self.cfg)
        return commands.queue_command(self.cfg, {
            "intent": "read_board",
            "scope": "board",
            "target": "local",
            "approval": True,
            "request_id": request_id,
            "idempotency_key": request_id,
            "store_version": listed["store_version"],
        }, "trevor")

    def test_malformed_audit_fails_closed_and_preserves_log(self):
        item, _replay = self._queue("C-auditfix01")
        path = commands.audit_path(self.cfg)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"type":"queued","request_id":"C-auditfix01"\n')
            handle.write("not-json\n")
        before = open(path, encoding="utf-8").read()
        with self.assertRaises(commands.CommandError) as caught:
            commands.read_audit(self.cfg)
        self.assertEqual(caught.exception.status, 500)
        with self.assertRaises(commands.CommandError):
            commands.list_commands(self.cfg)
        self.assertTrue(commands.is_frozen(self.cfg))
        self.assertEqual(open(path, encoding="utf-8").read(), before)
        with self.assertRaises(commands.CommandError):
            commands.queue_command(self.cfg, {
                "intent": "draft_local",
                "scope": "board",
                "target": "local",
                "approval": True,
                "request_id": "C-auditfix02",
                "store_version": 2,
            }, "trevor")
        store = commands.load_store_unlocked(self.cfg)
        ids = [row.get("request_id") for row in store["items"]]
        self.assertEqual(ids, [item["request_id"]])
        self.assertEqual(open(path, encoding="utf-8").read(), before)

    def test_truncated_audit_fails_closed_without_duplicate(self):
        item, _replay = self._queue("C-auditfix03")
        path = commands.audit_path(self.cfg)
        raw = open(path, encoding="utf-8").read()
        open(path, "w", encoding="utf-8").write(raw.rstrip("\n")[:-12])
        before = open(path, encoding="utf-8").read()
        with self.assertRaises(commands.CommandError):
            commands.read_audit(self.cfg)
        with self.assertRaises(commands.CommandError):
            listed = commands.list_commands(self.cfg)
            commands.queue_command(self.cfg, {
                "intent": "read_board",
                "scope": "board",
                "target": "local",
                "approval": True,
                "request_id": "C-auditfix03",
                "idempotency_key": "C-auditfix03",
                "store_version": listed["store_version"],
            }, "trevor")
        store = commands.load_store_unlocked(self.cfg)
        self.assertEqual(len(store["items"]), 1)
        self.assertEqual(store["items"][0]["request_id"], item["request_id"])
        self.assertEqual(open(path, encoding="utf-8").read(), before)


class LayoutAndSandboxTests(unittest.TestCase):
    def test_narrow_and_large_text_do_not_keep_sticky_chips(self):
        css = open(os.path.join(ROOT, "app.html"), encoding="utf-8").read()
        self.assertIn("#status { position: static; }", css)
        self.assertIn("html.large-text #status { position: static; }", css)
        self.assertIn("scroll-padding-bottom: 96px", css)
        self.assertIn("calc(96px + env(safe-area-inset-bottom))", css)
        self.assertIn("padding-right: calc(68px + env(safe-area-inset-right))", css)
        self.assertIn(":focus-visible", css)

    def test_source_network_and_writes_stay_bounded(self):
        unexpected = []
        for dirpath, dirs, files in os.walk(ROOT):
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, ROOT)
                text = open(path, encoding="utf-8").read()
                if not rel.startswith("tests/") and ("smtplib" in text or "slack.com" in text or "hooks.slack" in text):
                    unexpected.append(rel + " send")
                if "urllib.request" in text and not rel.startswith("tests/") and rel not in NETWORK_OK and rel != "verify_ui.py":
                    unexpected.append(rel + " network")
                if rel.startswith("tests/") and "urlopen" in text and "127.0.0.1" not in text:
                    unexpected.append(rel + " nonlocal test fetch")
                if rel in NETWORK_OK:
                    for needle in NETWORK_OK[rel]:
                        self.assertIn(needle, text)
        self.assertEqual(unexpected, [])
        server = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
        self.assertNotIn("/api/commands/ed-claim", server)
        self.assertNotIn("ED_CLAIM_TOKEN", server)


if __name__ == "__main__":
    unittest.main()
