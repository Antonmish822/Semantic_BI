"""Read-only daily audit. Private configuration never appears in reports."""
import argparse
import fcntl
import hashlib
import json
import os
import random
import sqlite3
import threading
import time
import uuid
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode

import boto3
import yaml
from rdflib import Graph
from rdflib.compare import isomorphic

from .reports import atomic, now, stamp, publish
from ..config import load_config
from ..mapper import load_mappings, mapping_fingerprint, transform_event
from ..v2.protocol import object_json, sha256, validate_event
from ..v2.runner import read_contract_state, _base_snapshot, _read

class BudgetExhausted(Exception):
    pass

class Rest:
    def __init__(self, url, db, limit=200, rate=2):
        self.url, self.db, self.limit = url.rstrip("/") + "/", db, limit
        self.interval = 1 / min(2, max(0.1, rate))
        self.last = 0
        self.calls = self.http = 0
        db.execute("CREATE TABLE IF NOT EXISTS budget(day TEXT PRIMARY KEY, used INTEGER NOT NULL)")
        db.commit()

    def call(self, method, params):
        for attempt in range(3):
            time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
            day = now().date().isoformat()
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("INSERT OR IGNORE INTO budget VALUES (?,0)", (day,))
                used = self.db.execute("SELECT used FROM budget WHERE day=?", (day,)).fetchone()[0]
                if used >= self.limit:
                    raise BudgetExhausted()
                self.db.execute("UPDATE budget SET used=used+1 WHERE day=?", (day,))
            self.calls += 1
            self.http += 1
            self.last = time.monotonic()
            req = Request(self.url + method + ".json", json.dumps(params).encode(),
                          {"Content-Type": "application/json"})
            try:
                with urlopen(req, timeout=30) as response:
                    data = json.load(response)
                if "error" in data:
                    raise RuntimeError("rest_api")
                return data
            except HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise RuntimeError("rest_http") from None
            except (URLError, TimeoutError, OSError):
                if attempt == 2:
                    raise RuntimeError("rest_transport") from None
            time.sleep(min(8, 2 ** attempt))

def snapshot(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("sqlite_integrity")
        db.execute("BEGIN")
        meta = dict(db.execute("SELECT key,value FROM meta"))
        rows = [dict(r) for r in db.execute("SELECT * FROM entities WHERE deleted=0")]
        db.commit()
        return meta, rows
    finally:
        db.close()

def aggregate(checks):
    for status in ("error", "mismatch", "incomplete", "pending"):
        if any(c["status"] == status for c in checks):
            return status
    return "ok"

def normalize(value):
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "Y" if value else "N"
    return str(value)

def run(cfg):
    root = Path(cfg["report_dir"])
    root.mkdir(parents=True, exist_ok=True)
    private = Path(cfg["private_dir"])
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (private / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The lock proves that a previous heartbeat has no live owner.
        previous = root / "running.json"
        if previous.exists():
            try:
                old = json.loads(previous.read_text())
                from .reports import ID
                if ID.fullmatch(str(old.get("audit_id", ""))):
                    publish(root, {"schema_version": 1, "audit_id": old["audit_id"],
                        "started_at": old["started_at"], "finished_at": stamp(),
                        "status": "incomplete", "target": {}, "checks": [
                            {"id": "worker", "status": "incomplete", "reason": "interrupted"}]})
            except (OSError, ValueError, KeyError, TypeError):
                pass
        started = now()
        audit_id = "daily-" + started.strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
        running = {"audit_id": audit_id, "started_at": stamp(started)}
        stop = threading.Event()
        def heartbeat():
            while not stop.is_set():
                atomic(root / "running.json", dict(running, heartbeat_at=stamp()))
                stop.wait(30)
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        checks = []
        report = {"schema_version": 1, **running, "target": {}, "checks": []}
        rest = None
        db = sqlite3.connect(private / "budget.sqlite3")
        def check(id, status, **kw):
            checks.append(dict(id=id, status=status, **kw))
        try:
            loader = load_config(Path(cfg["loader_config"]))
            loader = replace(loader, checkpoint_path=Path(cfg["checkpoint"]),
                             snapshot_archive=Path(cfg["archive"]),
                             registry_path=Path(cfg["registry"]), schemas_root=Path(cfg["schemas"]))
            mappings = load_mappings(loader)
            fingerprint = mapping_fingerprint(loader, mappings)
            meta, rows = snapshot(loader.checkpoint_path)
            target = report["target"] = {"portal_id": loader.portal_id,
                "repository": loader.graphdb_repository, "epoch_id": meta.get("epoch_id"),
                "revision": int(meta.get("observed_state_revision") or 0),
                "base_manifest_sha256": meta.get("base_manifest_sha256"),
                "applied_tip_run_id": meta.get("applied_tip_run_id"), "mapping_fingerprint": fingerprint}
            report["seed"] = seed = started.strftime("%Y%m%d")
            threshold = started - timedelta(days=90)
            report["window"] = {"reference_at": stamp(started), "activity_from": stamp(threshold)}
            next_time = started.replace(hour=int(cfg.get("hour_utc", 4)), minute=0, second=0, microsecond=0)
            if next_time <= started:
                next_time += timedelta(days=1)
            report["next_scheduled_at"] = stamp(next_time)
            s3 = boto3.client("s3", endpoint_url=loader.endpoint_url, region_name=loader.region,
                              aws_access_key_id=loader.access_key, aws_secret_access_key=loader.secret_key)
            class Meter:
                bytes = 0
                def get_object(self, **kw):
                    response = s3.get_object(**kw)
                    response["Body"] = MeterBody(response["Body"], self)
                    return response
            class MeterBody:
                def __init__(self, body, meter):
                    self.body, self.meter = body, meter
                def read(self, *a):
                    b = self.body.read(*a)
                    self.meter.bytes += len(b)
                    return b
            meter = Meter()
            state, _ = read_contract_state(meter, loader)
            _base_snapshot(meter, loader, state)
            same = (state["epoch_id"] == meta.get("epoch_id") and
                    state["base_manifest_sha256"] == meta.get("base_manifest_sha256") and
                    state["revision"] == int(meta.get("observed_state_revision") or 0) and
                    state["tip_run_id"] == (meta.get("applied_tip_run_id") or meta.get("epoch_id")))
            check("s3_checkpoint", "ok" if same else "pending", reason=None if same else "cursor_lag")
            digest = hashlib.file_digest(loader.snapshot_archive.open("rb"), "sha256").hexdigest()
            check("archive_sha", "ok" if digest == meta.get("snapshot_archive_sha256") else "error")
            check("mapping", "ok" if fingerprint == meta.get("mapping_version") else "error")
            status_path = Path(cfg["loader_status"])
            try:
                ls = json.loads(status_path.read_text())
                age = (started - __import__("datetime").datetime.fromisoformat(ls["updated_at"])).total_seconds()
                check("loader", "ok" if age < int(cfg.get("loader_max_age", 600)) and ls.get("state") in ("waiting", "running", "idle") else "pending")
            except (ValueError, OSError, KeyError):
                check("loader", "incomplete", reason="loader_status")
            # RDF4J context listing, explicit graphs only.
            base = loader.store_url + "/repositories/" + quote(loader.graphdb_repository, safe="")
            headers = {"Accept": "application/sparql-results+json"}
            if loader.store_username:
                import base64
                token = base64.b64encode((loader.store_username + ":" + (loader.store_password or "")).encode()).decode()
                headers["Authorization"] = "Basic " + token
            t = time.monotonic()
            with urlopen(Request(base + "/contexts", headers=headers), timeout=loader.store_timeout) as response:
                contexts = {v["contextID"]["value"] for v in json.load(response)["results"]["bindings"]}
            from ..identity import entity_graph_uri
            prefix = loader.graph_namespace.rstrip(":") + ":" + quote(loader.portal_id, safe="") + ":"
            actual = {x for x in contexts if x.startswith(prefix)}
            expected = {r["graph_uri"] for r in rows}
            missing, extra = len(expected - actual), len(actual - expected)
            check("graph_contexts", "mismatch" if missing or extra else "ok", checked=len(actual),
                  planned=len(expected), missing=missing, extra=extra)
            report["rdf_seconds"] = round(time.monotonic() - t, 3)
            by_type = {}
            for row in rows:
                kind = row["entity_key"].split("/")[1]
                by_type.setdefault(kind, []).append(row)
            private_cfg = json.loads(Path(cfg["webhook_config"]).read_text())
            rest = Rest(private_cfg["BITRIX24_WEBHOOK_URL"], db, int(cfg.get("daily_limit", 200)), float(cfg.get("rate", 2)))
            filters = [("lead_total", "crm.lead.list", {}, len(by_type.get("lead", []))),
                       ("deal_total", "crm.deal.list", {}, len(by_type.get("deal", []))),
                       ("lead_in_progress", "crm.lead.list", {"STATUS_SEMANTIC_ID": "P"}, None),
                       ("activity_open", "crm.activity.list", {"COMPLETED": "N"}, None),
                       ("activity_recent", "crm.activity.list", {">=LAST_UPDATED": stamp(threshold)}, None)]
            for name, method, filt, local in filters:
                if local is None:
                    kind = "lead" if name == "lead_in_progress" else "activity"
                    local = 0
                    for r in by_type.get(kind, []):
                        # Filtered counts require verified source events.
                        key = r["source_key"]
                        if not key or not r["sha256"]:
                            raise ValueError("source_reference")
                        import zipfile
                        if "archive" not in locals():
                            archive = zipfile.ZipFile(loader.snapshot_archive)
                        entry = hashlib.sha256(key.encode()).hexdigest() + ".json"
                        try:
                            body = archive.read(entry)
                        except KeyError:
                            body = _read(meter, loader, key, loader.max_event_bytes)
                        if sha256(body) != r["sha256"]:
                            raise ValueError("source_sha")
                        payload = object_json(body, key)["payload"]
                        if name == "lead_in_progress":
                            local += payload.get("STATUS_SEMANTIC_ID") == "P"
                        elif name == "activity_open":
                            local += payload.get("COMPLETED") in ("N", False, "0")
                        else:
                            from ..v2.protocol import normalize_timestamp
                            dt = normalize_timestamp(payload.get("LAST_UPDATED"))
                            local += bool(dt and dt >= stamp(threshold.replace(microsecond=0)))
                response = rest.call(method, {"filter": filt, "select": ["ID"], "start": 0})
                remote = response.get("total")
                if type(remote) is not int:
                    check(name, "incomplete", reason="missing_total", local=local)
                else:
                    check(name, "ok" if remote == local else "pending", remote=remote, local=local,
                          difference=remote-local, reason=None if remote == local else "scope_or_lag")
            # Sample verified source events and compare current CRM fields.
            import zipfile
            archive = zipfile.ZipFile(loader.snapshot_archive)
            sample_size = min(30, max(1, int(cfg.get("sample_size", 30))))
            rng = random.Random(seed)
            rdf_candidates = []
            for kind in ("lead", "deal", "activity"):
                candidates = by_type.get(kind, [])
                recent = sorted(candidates, key=lambda r: r["source_modified_at"] or "", reverse=True)[:(sample_size + 1)//2]
                remaining = [r for r in candidates if r not in recent]
                sample = recent + rng.sample(remaining, min(sample_size-len(recent), len(remaining)))
                matched = 0
                for r in sample:
                    key = r["source_key"]
                    entry = hashlib.sha256(key.encode()).hexdigest() + ".json"
                    try:
                        body = archive.read(entry)
                    except KeyError:
                        body = _read(meter, loader, key, loader.max_event_bytes)
                    if sha256(body) != r["sha256"]:
                        raise ValueError("source_sha")
                    event = object_json(body, key)
                    ref = {"key": key, "entity": kind, "event_id": r["event_id"],
                           "graph_id": f"urn:bitrix24:graph:{loader.portal_id}:{r['event_id']}"}
                    validate_event(event, ref, loader.portal_id)
                    payload = event["payload"]
                    data = rest.call("crm." + kind + ".list",
                        {"filter": {"ID": payload["ID"]}, "select": list(payload), "start": 0})
                    records = data.get("result") or []
                    if isinstance(records, dict):
                        records = records.get("items", [])
                    if records and all(normalize(records[0].get(k)) == normalize(v)
                                       for k, v in payload.items()):
                        matched += 1
                    rdf_candidates.append((r, event))
                check(kind + "_fields", "ok" if matched == len(sample) and sample else "pending" if sample else "incomplete",
                      checked=len(sample), planned=sample_size, matched=matched, reason=None if matched == len(sample) else "fields_or_visibility")
            # Bound reverse traversal to two pages per type. Record incomplete coverage.
            for kind, field in (("lead", "DATE_MODIFY"), ("deal", "DATE_MODIFY"),
                                ("activity", "LAST_UPDATED")):
                known = {r["entity_key"].split("/", 2)[2] for r in by_type.get(kind, [])}
                offset, seen, absent = 0, 0, 0
                for page in range(2):
                    response = rest.call("crm." + kind + ".list", {
                        "filter": {">=" + field: stamp(started - timedelta(hours=24))},
                        "select": ["ID"], "start": offset})
                    records = response.get("result") or []
                    if isinstance(records, dict):
                        records = records.get("items", [])
                    for item in records:
                        seen += 1
                        absent += str(item["ID"]) not in known
                    offset = response.get("next")
                    if offset is None:
                        break
                check(kind + "_fresh_reverse", "pending" if absent else "incomplete" if offset is not None else "ok",
                      checked=seen, missing=absent,
                      reason="page_limit" if offset is not None else "loader_lag" if absent else None)
            selected = [x for x in rdf_candidates if x[0]["entity_key"].split("/")[1] == "activity"][:20]
            matched = 0
            for r, event in selected:
                response = rest.call("crm.activity.binding.list", {"activityId": event["payload"]["ID"], "start": 0})
                bindings = list(response.get("result") or [])
                while response.get("next") is not None:
                    response = rest.call("crm.activity.binding.list", {"activityId": event["payload"]["ID"], "start": response["next"]})
                    bindings.extend(response.get("result") or [])
                norm = lambda items: {(str(x.get("entityTypeId", x.get("ENTITY_TYPE_ID"))),
                                       str(x.get("entityId", x.get("ENTITY_ID")))) for x in items}
                matched += norm(bindings) == norm(event.get("bindings") or [])
            binding_plan = min(20, sample_size)
            check("activity_bindings", "ok" if matched == binding_plan else "pending" if selected else "incomplete",
                  checked=len(selected), planned=binding_plan, matched=matched)
            t = time.monotonic()
            matched = checked = 0
            unavailable = False
            for r, event in rdf_candidates[:20]:
                uri = r["graph_uri"]
                url = base + "/statements?" + urlencode({"context": "<" + uri + ">", "includeInferred": "false"})
                hdr = dict(headers, Accept="application/rdf+xml")
                try:
                    with urlopen(Request(url, headers=hdr), timeout=min(30, loader.store_timeout)) as response:
                        actual_graph = Graph().parse(data=response.read(), format="xml")
                    expected_graph = Graph().parse(data=transform_event(loader, mappings, event,
                        r["source_key"][len(loader.events_prefix):]), format="xml")
                    checked += 1
                    matched += isomorphic(actual_graph, expected_graph)
                except (TimeoutError, URLError, OSError):
                    unavailable = True
                    break
            n = min(20, len(rdf_candidates))
            check("rdf_projection", "incomplete" if unavailable or n < 20 else "pending" if matched != n else "ok",
                  checked=checked, planned=20, matched=matched,
                  reason="rdf_unavailable" if unavailable else None)
            report["rdf_seconds"] += round(time.monotonic() - t, 3)
            end, _ = snapshot(loader.checkpoint_path)
            if meta != end:
                check("stable_boundary", "pending", reason="checkpoint_changed")
            else:
                check("stable_boundary", "ok")
            report["s3_bytes"] = meter.bytes

        except BudgetExhausted:
            check("budget", "incomplete", reason="daily_limit")
        except Exception as exc:
            check("worker", "error", reason=type(exc).__name__)
        finally:
            if "meter" in locals():
                report["s3_bytes"] = meter.bytes
            stop.set()
            thread.join()
            db.close()
        report["checks"] = checks
        report["status"] = aggregate(checks)
        report["finished_at"] = stamp()
        report["duration_seconds"] = round((now()-started).total_seconds(), 3)
        report["budget"] = {"limit": int(cfg.get("daily_limit", 200)),
                            "rest_subrequests": rest.calls if rest else 0,
                            "http_requests": rest.http if rest else 0}
        publish(root, report)
        (root / "running.json").unlink(missing_ok=True)
        return report

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true", required=True)
    args = parser.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    report = run(cfg)
    print(json.dumps({"audit_id": report["audit_id"], "status": report["status"]}))

if __name__ == "__main__":
    main()
