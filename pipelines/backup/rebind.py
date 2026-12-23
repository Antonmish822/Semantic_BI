"""Rebind a staged checkpoint after comparing a restored source and target repository.

Both repositories must be offline to writers during verification. The source must
be restored from the supplied verified backup. No live checkpoint is modified.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

import requests
from rdflib import Dataset, Graph, URIRef
from rdflib.compare import isomorphic

from .cli import inspect_checkpoint, sqlite_backup, verify_package
from .graphdb import GraphDBRecovery
from ..bitrix24.config import load_config
from ..bitrix24.identity import entity_graph_uri
from ..bitrix24.mapper import load_mappings, mapping_fingerprint
from ..core.checkpoint import Checkpoint
from ..stores.graphdb import GraphDBStore


def contexts(base, auth, timeout):
    response = requests.get(base + "/contexts", headers={"Accept": "application/sparql-results+json"},
                            auth=auth, timeout=timeout)
    response.raise_for_status()
    return {row["contextID"]["value"] for row in response.json()["results"]["bindings"]}


_GRAPH_SUFFIX = re.compile(rb" <([^<> \t\r\n]+)> \.\s*$")


def export_explicit(base, auth, timeout, path):
    with requests.get(base + "/statements", params={"infer": "false"},
                      headers={"Accept": "application/n-quads"}, auth=auth,
                      timeout=timeout, stream=True) as response:
        response.raise_for_status()
        with path.open("wb") as stream:
            for chunk in response.iter_content(1024 * 1024):
                stream.write(chunk)


def graph_signatures(path, graphs):
    """Order-independent signatures of explicit N-Quads, grouped by graph."""
    known = {uri.encode(): uri for uri in graphs}
    signatures = {uri: [0, 0] for uri in graphs}
    with path.open("rb") as stream:
        for line in stream:
            match = _GRAPH_SUFFIX.search(line)
            uri = known.get(match.group(1)) if match else None
            if uri is None:
                continue  # Default graph is checked separately.
            entry = signatures[uri]
            entry[0] += 1
            entry[1] = (entry[1] + int.from_bytes(hashlib.sha256(line.strip()).digest(), "big")) % (1 << 256)
    return signatures


def compare_exports(left_path, right_path, graphs, expected_quads):
    left = graph_signatures(left_path, graphs)
    right = graph_signatures(right_path, graphs)
    if sum(v[0] for v in left.values()) != expected_quads or sum(v[0] for v in right.values()) != expected_quads:
        raise ValueError("Exported named graph count differs from backup")
    different = {uri for uri in graphs if left[uri] != right[uri]}
    if not different:
        return
    # Blank node identifiers may change during import. Parse only graphs whose
    # serialized signatures differ and compare their RDF structure.
    def collect(path):
        known = {uri.encode(): uri for uri in different}
        result = {uri: [] for uri in different}
        with path.open("rb") as stream:
            for line in stream:
                match = _GRAPH_SUFFIX.search(line)
                uri = known.get(match.group(1)) if match else None
                if uri:
                    result[uri].append(line)
        return result
    a, b = collect(left_path), collect(right_path)
    for uri in different:
        graphs_to_compare = []
        for lines in (a[uri], b[uri]):
            dataset = Dataset()
            dataset.parse(data=b"".join(lines).decode("utf-8"), format="nquads")
            graphs_to_compare.append(dataset.graph(URIRef(uri)))
        if not isomorphic(*graphs_to_compare):
            raise ValueError("Named graph content differs")


def default_graph(base, auth, timeout):
    response = requests.get(base + "/statements", params={"infer": "false", "context": "null"},
                            headers={"Accept": "application/n-triples"}, auth=auth, timeout=timeout)
    response.raise_for_status()
    return Graph().parse(data=response.content, format="nt")


def rebind(package: Path, config, restored_source: str, target: str, output: Path):
    manifest, _, source_checkpoint = verify_package(package)
    store = manifest["store"]
    if config.backend != "graphdb" or store["backend"] != "graphdb":
        raise ValueError("GraphDB is required")
    if restored_source != store["repository"] or target != config.graphdb_repository or target == restored_source:
        raise ValueError("Source or target repository mismatch")
    if output.exists() or output.resolve() == source_checkpoint.resolve():
        raise ValueError("Output must be a new checkpoint")
    info = inspect_checkpoint(source_checkpoint)
    meta = info["meta"]
    old_identity = store["identity"]
    new_identity = GraphDBStore(config.store_url, target).endpoint
    fingerprint = mapping_fingerprint(config, load_mappings(config))
    if (meta["store_identity"] != old_identity or meta.get("mapping_version") != fingerprint
            or info["active_entities"] != manifest["checkpoint"]["active_entities"]):
        raise ValueError("Checkpoint or mapping differs from backup")
    if not meta.get("snapshot_archive_sha256") or not meta.get("applied_tip_manifest_sha256"):
        raise ValueError("Incomplete checkpoint identity")
    auth = (config.store_username, config.store_password) if config.store_username else None
    timeout = config.store_timeout
    prefix = config.store_url + "/repositories/"
    source_url, target_url = (prefix + quote(name, safe="") for name in (restored_source, target))
    source_adapter = GraphDBRecovery(config.store_url, restored_source, config.store_username,
                                     config.store_password, timeout)
    target_adapter = GraphDBRecovery(config.store_url, target, config.store_username,
                                     config.store_password, timeout)
    expected_stats = manifest["rdf"]
    for adapter in (source_adapter, target_adapter):
        if adapter.dataset_stats() != expected_stats:
            raise ValueError("RDF counts differ from backup")
    source_graphs = contexts(source_url, auth, timeout)
    target_graphs = contexts(target_url, auth, timeout)
    if source_graphs != target_graphs:
        raise ValueError("Named graph sets differ")
    db = sqlite3.connect(source_checkpoint.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = list(db.execute("SELECT entity_key,graph_uri FROM entities WHERE deleted=0"))
        if any(uri != entity_graph_uri(config.graph_namespace, key) for key, uri in rows):
            raise ValueError("Entity namespace differs")
        if {uri for _, uri in rows} != source_graphs:
            raise ValueError("Checkpoint graph set differs from restored source")
    finally:
        db.close()
    if not isomorphic(default_graph(source_url, auth, timeout), default_graph(target_url, auth, timeout)):
        raise ValueError("Default graphs differ")
    with tempfile.TemporaryDirectory(prefix="graph-verify-") as directory:
        left, right = (Path(directory) / name for name in ("source.nq", "target.nq"))
        export_explicit(source_url, auth, timeout, left)
        export_explicit(target_url, auth, timeout, right)
        compare_exports(left, right, source_graphs, expected_stats["named_graph_quads"])
    verified = len(source_graphs)
    if any(adapter.dataset_stats() != expected_stats for adapter in (source_adapter, target_adapter)):
        raise ValueError("RDF changed during verification")
    if contexts(source_url, auth, timeout) != source_graphs or contexts(target_url, auth, timeout) != target_graphs:
        raise ValueError("Graph set changed during verification")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, filename = tempfile.mkstemp(prefix=".rebind-", dir=output.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        sqlite_backup(source_checkpoint, temporary)
        checkpoint = Checkpoint(temporary)
        try:
            expected = {key: meta[key] for key in (
                "base_manifest_key", "base_manifest_sha256", "epoch_id", "snapshot_archive_sha256",
                "mapping_version", "applied_tip_run_id", "applied_tip_manifest_sha256", "observed_state_revision")}
            checkpoint.rebind_verified_copy_v2(old_identity, new_identity, expected)
            if checkpoint.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Rebound checkpoint integrity check failed")
        finally:
            checkpoint.close()
        os.link(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
        temporary.with_suffix(temporary.suffix + ".lock").unlink(missing_ok=True)
        Path(str(temporary) + "-wal").unlink(missing_ok=True)
        Path(str(temporary) + "-shm").unlink(missing_ok=True)
    return {"verified_graphs": verified, "mapping_fingerprint": fingerprint,
            "epoch_id": meta["epoch_id"], "applied_tip_run_id": meta["applied_tip_run_id"],
            "observed_state_revision": meta["observed_state_revision"]}


def main():
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--confirm-restored-source", required=True)
    parser.add_argument("--confirm-target", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(rebind(args.package, load_config(args.config), args.confirm_restored_source,
                            args.confirm_target, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
