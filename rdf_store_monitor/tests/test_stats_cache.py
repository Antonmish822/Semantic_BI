import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from stats_cache import StatsCache


PAYLOAD = {"total_graphs": 2, "by_type": {"deal": 2}, "by_date": [],
           "updated_at": "2026-12-23T00:00:00Z"}


class StatsCacheTests(unittest.TestCase):
    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Background worker did not reach expected state")

    def test_single_refresh_persistence_and_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stats.json"
            started, release = threading.Event(), threading.Event()
            calls = []

            def calculate():
                calls.append(1)
                started.set()
                release.wait(3)
                return PAYLOAD

            cache = StatsCache(path, "repo-a", calculate)
            self.assertEqual(cache.get()[0], 202)
            self.assertTrue(started.wait(1))
            for _ in range(10):
                self.assertEqual(cache.get()[0], 202)
            release.set()
            self.wait_for(lambda: cache.get()[0] == 200)
            self.assertEqual(len(calls), 1)
            cache.close()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            restored = StatsCache(path, "repo-a", lambda: self.fail("unexpected refresh"))
            self.assertEqual(restored.get()[1]["total_graphs"], 2)
            restored.close()
            other = StatsCache(path, "repo-b", lambda: PAYLOAD)
            self.assertEqual(other.get()[0], 202)
            other.close()

    def test_failure_retains_previous_result_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stats.json"
            initial = StatsCache(path, "repo", lambda: PAYLOAD)
            initial.get()
            self.wait_for(lambda: initial.get()[0] == 200)
            initial.close()
            data = json.loads(path.read_text())
            data["saved_at"] = time.time() - 100
            path.write_text(json.dumps(data))
            calls = []

            def calculate():
                calls.append(1)
                if len(calls) == 1:
                    raise TimeoutError()
                return PAYLOAD

            cache = StatsCache(path, "repo", calculate, refresh_seconds=10, retry_seconds=1)
            self.assertTrue(cache.get()[1]["stale"])
            self.wait_for(lambda: cache.failed)
            self.assertEqual(cache.get()[0], 200)
            self.wait_for(lambda: len(calls) == 2 and not cache.failed)
            self.assertFalse(cache.get()[1]["stale"])
            cache.close()

    def test_graphdb_contexts_filter_and_stats(self):
        client = server.create_store_client({"RDF_BACKEND": "graphdb",
            "RDF_URL": "http://graphdb:7200", "GRAPHDB_REPOSITORY": "repo",
            "GRAPH_PREFIX": "urn:test:"})
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({"results": {"bindings": [
            {"contextID": {"type": "uri", "value": "urn:test:deal:1"}},
            {"contextID": {"type": "uri", "value": "urn:test:deal:1"}},
            {"contextID": {"type": "uri", "value": "urn:other:deal:2"}},
            {"contextID": {"type": "bnode", "value": "node"}},
        ]}}).encode()
        with patch.object(server, "urlopen", return_value=response) as request, \
                patch.object(client, "select", return_value=[
                    {"day": {"value": "2026-01-01"}, "graphs": {"value": "1"}}]):
            result = client.stats()
        self.assertTrue(request.call_args.args[0].full_url.endswith("/repo/contexts"))
        self.assertEqual(result["total_graphs"], 1)
        self.assertEqual(result["by_type"], {"deal": 1})
        self.assertEqual(result["dated_graphs"], 1)


if __name__ == "__main__":
    unittest.main()
