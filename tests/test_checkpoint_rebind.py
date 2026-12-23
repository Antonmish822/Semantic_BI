import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rdflib import Graph

from pipelines.backup import rebind as module
from pipelines.bitrix24.identity import entity_graph_uri
from pipelines.core.checkpoint import Checkpoint


class RebindTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.sqlite3"
        self.output = self.root / "target.sqlite3"
        self.key = "portal/deal/1"
        self.uri = entity_graph_uri("urn:test", self.key)
        checkpoint = Checkpoint(self.source)
        checkpoint.bind_store_v2("graphdb", "http://old/repositories/old/rdf-graphs/service")
        checkpoint.save_entity(self.key, self.uri, "event", None, False)
        for key in ("base_manifest_key", "base_manifest_sha256", "epoch_id", "snapshot_archive_sha256",
                    "mapping_version", "applied_tip_run_id", "applied_tip_manifest_sha256",
                    "observed_state_revision"):
            checkpoint.set_meta(key, "fingerprint" if key == "mapping_version" else "value")
        checkpoint.close()
        self.config = SimpleNamespace(backend="graphdb", graphdb_repository="bitrix24",
            store_url="http://new", store_username=None, store_password=None, store_timeout=30,
            graph_namespace="urn:test")

    def exercise(self, mismatch=False):
        manifest = {"store": {"backend": "graphdb", "repository": "old",
                    "identity": "http://old/repositories/old/rdf-graphs/service"},
                    "checkpoint": {"active_entities": 1}, "rdf": {"named_graphs": 1}}
        def export(base, auth, timeout, path):
            value = "different" if mismatch and "/bitrix24" in base else "same"
            path.write_text(f'<urn:s> <urn:p> <urn:{value}> <{self.uri}> .\n')
        with patch.object(module, "verify_package", return_value=(manifest, None, self.source)), \
             patch.object(module, "load_mappings", return_value=[]), \
             patch.object(module, "mapping_fingerprint", return_value="fingerprint"), \
             patch.object(module, "GraphDBRecovery") as recovery, \
             patch.object(module, "contexts", return_value={self.uri}), \
             patch.object(module, "default_graph", return_value=Graph()), \
             patch.object(module, "export_explicit", side_effect=export):
            manifest["rdf"]["named_graph_quads"] = 1
            recovery.return_value.dataset_stats.return_value = manifest["rdf"]
            return module.rebind(self.root, self.config, "old", "bitrix24", self.output)

    def test_verified_copy_only(self):
        result = self.exercise()
        self.assertEqual(result["verified_graphs"], 1)
        for path, expected in ((self.source, "http://old/repositories/old/rdf-graphs/service"),
                               (self.output, "http://new/repositories/bitrix24/rdf-graphs/service")):
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='store_identity'").fetchone()[0], expected)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_different_graph_never_creates_checkpoint(self):
        with self.assertRaisesRegex(ValueError, "content differs"):
            self.exercise(mismatch=True)
        self.assertFalse(self.output.exists())

    def test_blank_nodes_compare_by_structure(self):
        left, right = self.root / "left.nq", self.root / "right.nq"
        left.write_text(f'<urn:s> <urn:p> _:first <{self.uri}> .\n_:first <urn:q> <urn:o> <{self.uri}> .\n')
        right.write_text(f'_:second <urn:q> <urn:o> <{self.uri}> .\n<urn:s> <urn:p> _:second <{self.uri}> .\n')
        module.compare_exports(left, right, {self.uri}, 2)
        right.write_text(f'_:second <urn:q> <urn:changed> <{self.uri}> .\n<urn:s> <urn:p> _:second <{self.uri}> .\n')
        with self.assertRaisesRegex(ValueError, "content differs"):
            module.compare_exports(left, right, {self.uri}, 2)


if __name__ == "__main__":
    unittest.main()
