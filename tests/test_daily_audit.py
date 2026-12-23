import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipelines.bitrix24.audit.reports import api, publish, report_at, stamp
from pipelines.bitrix24.audit.__main__ import Rest, BudgetExhausted, aggregate

class AuditTests(unittest.TestCase):
    def report(self):
        return {"schema_version": 1, "audit_id": "daily-20261223T040000Z-aabbccdd",
                "started_at": stamp(), "finished_at": stamp(), "status": "incomplete",
                "target": {"repository": "test"}, "checks": []}

    def test_publication_and_identity(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(api(d, "/api/audit/status")["status"], "unknown")
            publish(d, self.report())
            self.assertEqual(api(d, "/api/audit/status")["status"], "incomplete")
            self.assertEqual(api(d, "/api/audit/status", identity={"repository":"other"})["status"], "stale")
            self.assertEqual(len(api(d, "/api/audit/history")["runs"]), 1)
            with self.assertRaises(ValueError):
                report_at(d, "../../private")
            with self.assertRaises(FileExistsError):
                publish(d, self.report())

    def test_corrupt_and_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "secret").write_text("{}")
            (root / "latest.json").symlink_to(root / "secret")
            self.assertEqual(api(d, "/api/audit/status")["status"], "unknown")
            self.assertEqual(api(d, "/api/audit/status")["reason"], "invalid_report")

    def test_budget_persists(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "budget"
            db = sqlite3.connect(path)
            rest = Rest("https://example.invalid", db, limit=1)
            class Response:
                def __enter__(self): return self
                def __exit__(self, *args): pass
                def read(self): return b'{"result":[]}'
            with patch("pipelines.bitrix24.audit.__main__.urlopen", return_value=Response()):
                rest.call("test", {})
            db.close()
            db = sqlite3.connect(path)
            with self.assertRaises(BudgetExhausted):
                Rest("https://example.invalid", db, limit=1).call("test", {})
            db.close()

    def test_priority(self):
        self.assertEqual(aggregate([{"status":"pending"},{"status":"mismatch"}]), "mismatch")
