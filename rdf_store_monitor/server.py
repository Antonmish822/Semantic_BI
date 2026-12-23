#!/usr/bin/env python3
"""Read-only local dashboard for Bitrix24 sync and RDF-store status."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, quote_plus, urlsplit, parse_qs
from urllib.request import Request, urlopen

try:
    from .stats_cache import StatsCache
except ImportError:
    from stats_cache import StatsCache

ROOT = Path(__file__).resolve().parent
ARCHIVE_CHECK: dict[str, object] = {}
STATS_CACHE = None
STATS_CACHE_LOCK = threading.Lock()
OVERVIEW_STORE = {"at": 0.0, "busy": False, "data": None}
OVERVIEW_LOCK = threading.Lock()


def load_dotenv() -> None:
    path = Path(os.environ.get("DASHBOARD_ENV_FILE", ROOT / ".env"))
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def sparql_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def load_query(name: str, graph_prefix: str) -> str:
    template = (ROOT / "queries" / name).read_text(encoding="utf-8")
    marker = "{{graph_prefix}}"
    if template.count(marker) != 1:
        raise ValueError(f"SPARQL template {name} must contain exactly one graph prefix marker")
    return template.replace(marker, sparql_literal(graph_prefix))


class RDFStoreClient:
    def __init__(self, backend: str, query_url: str, username: str, password: str,
                 graph_prefix: str, timeout: float) -> None:
        self.backend = backend
        self.backend_name = {"fuseki": "Fuseki", "graphdb": "GraphDB"}[backend]
        self.query_url = query_url
        self.username = username
        self.password = password
        self.graph_prefix = graph_prefix
        self.timeout = timeout

    def select(self, query: str) -> list[dict[str, dict[str, str]]]:
        body = ("query=" + quote_plus(query)).encode()
        headers = {
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        }
        if self.username:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        request = Request(self.query_url, data=body, headers=headers, method="POST")
        with urlopen(request, timeout=self.timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
        return result.get("results", {}).get("bindings", [])

    def graph_uris(self) -> set[str]:
        if self.backend != "graphdb":
            query = load_query("graphs_in_scope.rq", self.graph_prefix)
            return {row["g"]["value"] for row in self.select(query)}
        headers = {"Accept": "application/sparql-results+json"}
        if self.username:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        request = Request(self.query_url + "/contexts", headers=headers)
        with urlopen(request, timeout=self.timeout) as response:
            rows = json.load(response)["results"]["bindings"]
        return {row["contextID"]["value"] for row in rows
                if row["contextID"].get("type") == "uri"
                and row["contextID"]["value"].startswith(self.graph_prefix)}

    def stats(self) -> dict[str, object]:
        date_query = load_query("graphs_by_created_at.rq", self.graph_prefix)
        graph_uris = self.graph_uris()
        date_rows = self.select(date_query)
        counts: dict[str, int] = {}
        for graph in graph_uris:
            tail = graph[len(self.graph_prefix):]
            entity_type = tail.split(":", 1)[0] if ":" in tail else "unknown"
            if not entity_type.replace("_", "").replace("-", "").isalnum():
                entity_type = "other"
            counts[entity_type] = counts.get(entity_type, 0) + 1
        timeline = []
        for row in date_rows:
            try:
                count = int(row["graphs"]["value"])
            except (KeyError, ValueError):
                continue
            timeline.append({"date": row["day"]["value"], "graphs": count})
        return {
            "backend": self.backend,
            "backend_name": self.backend_name,
            "total_graphs": len(graph_uris),
            "dated_graphs": sum(item["graphs"] for item in timeline),
            "by_type": dict(sorted(counts.items(), key=lambda item: (-item[1], item[0]))),
            "by_date": timeline,
            "date_predicate": "createdAt",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def monitor_stats(self) -> dict[str, object]:
        query = """SELECT ?kind (COUNT(DISTINCT ?g) AS ?graphs) WHERE {
  VALUES (?kind ?marker) { ("lead" ":lead:") ("deal" ":deal:") ("activity" ":activity:")
                           ("user" ":user:") ("category" ":category:")
                           ("stage" ":stage:") ("source" ":source:") }
  GRAPH ?g { ?s ?p ?o }
  FILTER(STRSTARTS(STR(?g), {{graph_prefix}}) && CONTAINS(STR(?g), ?marker))
} GROUP BY ?kind"""
        query = query.replace("{{graph_prefix}}", sparql_literal(self.graph_prefix))
        rows = self.select(query)
        types = {kind: {"graphs": 0, "modified_graphs": 0,
                        "latest_modified_at": None, "latest_created_at": None}
                 for kind in ("lead", "deal", "activity", "user", "category", "stage", "source")}
        for row in rows:
            kind = row["kind"]["value"]
            if kind in types:
                types[kind]["graphs"] = int(row["graphs"]["value"])
        modified_query = """PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT ?kind (MAX(?modifiedDt) AS ?latest)
       (COUNT(DISTINCT ?modifiedGraph) AS ?modifiedGraphs) WHERE {
  VALUES (?kind ?marker) { ("lead" ":lead:") ("deal" ":deal:") ("activity" ":activity:")
                           ("user" ":user:") ("category" ":category:")
                           ("stage" ":stage:") ("source" ":source:") }
  GRAPH ?modifiedGraph {
    ?modifiedSubject <https://example.org/bitrix24#modifiedAt> ?modifiedRaw
  }
  FILTER(STRSTARTS(STR(?modifiedGraph), {{graph_prefix}})
         && CONTAINS(STR(?modifiedGraph), ?marker))
  FILTER(isLiteral(?modifiedRaw) && STR(?modifiedRaw) != "")
  BIND(xsd:dateTime(STR(?modifiedRaw)) AS ?modifiedDt)
  FILTER(BOUND(?modifiedDt))
} GROUP BY ?kind""".replace("{{graph_prefix}}", sparql_literal(self.graph_prefix))
        for row in self.select(modified_query):
            kind = row["kind"]["value"]
            if kind in types:
                types[kind]["modified_graphs"] = int(row["modifiedGraphs"]["value"])
                types[kind]["latest_modified_at"] = row.get("latest", {}).get("value")
        created_query = """PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT ?kind (MAX(?createdDt) AS ?latestCreatedAt) WHERE {
  VALUES (?kind ?marker) { ("lead" ":lead:") ("deal" ":deal:") ("activity" ":activity:")
                           ("user" ":user:") ("category" ":category:")
                           ("stage" ":stage:") ("source" ":source:") }
  GRAPH ?createdGraph {
    ?createdSubject <https://example.org/bitrix24#createdAt> ?createdRaw
  }
  FILTER(STRSTARTS(STR(?createdGraph), {{graph_prefix}})
         && CONTAINS(STR(?createdGraph), ?marker))
  FILTER(isLiteral(?createdRaw) && STR(?createdRaw) != "")
  BIND(xsd:dateTime(STR(?createdRaw)) AS ?createdDt)
  FILTER(BOUND(?createdDt))
} GROUP BY ?kind""".replace("{{graph_prefix}}", sparql_literal(self.graph_prefix))
        for row in self.select(created_query):
            kind = row["kind"]["value"]
            if kind in types:
                types[kind]["latest_created_at"] = row.get("latestCreatedAt", {}).get("value")
        return {"available": True, "backend": self.backend,
                "backend_name": self.backend_name, "types": types,
                "checked_at": datetime.now(timezone.utc).isoformat()}


def create_store_client(environ: dict[str, str] | None = None) -> RDFStoreClient:
    env = os.environ if environ is None else environ
    backend = env.get("RDF_BACKEND", "fuseki").strip().lower()
    if backend not in {"fuseki", "graphdb"}:
        raise ValueError("RDF_BACKEND must be 'fuseki' or 'graphdb'")

    if backend == "fuseki":
        base_url = (env.get("RDF_URL") or env.get("FUSEKI_URL") or
                    "http://127.0.0.1:3030/Persistent").rstrip("/")
        query_url = base_url + "/query"
        legacy_user, legacy_password = "FUSEKI_USERNAME", "FUSEKI_PASSWORD"
        legacy_timeout = "FUSEKI_TIMEOUT"
    else:
        base_url = (env.get("RDF_URL") or env.get("GRAPHDB_URL") or
                    "http://127.0.0.1:7200").rstrip("/")
        repository = env.get("GRAPHDB_REPOSITORY", "").strip()
        if not repository or "/" in repository:
            raise ValueError("GRAPHDB_REPOSITORY must be a repository name")
        query_url = f"{base_url}/repositories/{quote(repository, safe='')}"
        legacy_user, legacy_password = "GRAPHDB_USERNAME", "GRAPHDB_PASSWORD"
        legacy_timeout = "GRAPHDB_TIMEOUT"

    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("RDF_URL must be an absolute HTTP(S) URL")
    timeout = float(env.get("RDF_TIMEOUT") or env.get(legacy_timeout) or "30")
    if timeout <= 0:
        raise ValueError("RDF_TIMEOUT must be positive")
    return RDFStoreClient(
        backend=backend,
        query_url=query_url,
        username=env.get("RDF_USERNAME") or env.get(legacy_user, ""),
        password=env.get("RDF_PASSWORD") or env.get(legacy_password, ""),
        graph_prefix=env.get("GRAPH_PREFIX", "urn:bitrix24:entity:"),
        timeout=timeout,
    )


def loader_status() -> dict[str, object]:
    path = Path(os.environ.get("LOADER_STATUS_PATH", ""))
    if not str(path) or not path.is_file():
        return {"state": "unknown", "reason": "status_file_missing"}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(value["updated_at"].replace("Z", "+00:00"))
        age = max(0, int((datetime.now(timezone.utc) - updated).total_seconds()))
        if value.get("state") in {"running", "waiting"} and age > 180:
            value["state"] = "stale"
        value["age_seconds"] = age
        # Contract v2 calls the loader checkpoint pointer applied_tip_run_id;
        # keep the UI's historical field while preserving the original value.
        if not value.get("last_run_id") and "applied_tip_run_id" in value:
            value["last_run_id"] = value["applied_tip_run_id"]
        expected = value.get("snapshot_archive_sha256")
        if expected:
            path = os.environ.get("SNAPSHOT_ARCHIVE_PATH", "")
            try:
                archive = Path(path)
                stat = archive.stat()
                identity = (str(archive), stat.st_size, stat.st_mtime_ns)
                if ARCHIVE_CHECK.get("identity") != identity:
                    digest = hashlib.sha256()
                    with archive.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                    ARCHIVE_CHECK.update(identity=identity, sha256=digest.hexdigest())
                value["archive_verified"] = ARCHIVE_CHECK.get("sha256") == expected
            except (OSError, ValueError):
                value["archive_verified"] = False
        return value
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "unknown", "reason": "status_file_invalid"}


def exporter_status() -> dict[str, object]:
    bucket = os.environ.get("S3_BUCKET", "")
    portal = os.environ.get("S3_PORTAL_ID", "")
    if not bucket or not portal:
        return {"state": "unknown", "reason": "s3_config_missing"}
    try:
        import boto3
        client = boto3.client(
            "s3", endpoint_url=os.environ.get("S3_ENDPOINT_URL") or None,
            region_name=os.environ.get("S3_REGION", "ru-central1"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID") or None,
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY") or None,
        )
        prefix = f"bitrix24/{portal}/"
        state = json.loads(client.get_object(Bucket=bucket, Key=prefix + "state.json")["Body"].read())
        is_v2 = state.get("contract_version") == 2
        run_id = state.get("tip_run_id") if is_v2 else state.get("last_run_id")
        if is_v2 and run_id is None:
            # A v2 epoch can have a valid base snapshot before its first
            # incremental run. Use that manifest as the exporter's boundary.
            manifest_key = state.get("base_manifest_key")
            if not isinstance(manifest_key, str) or not manifest_key.startswith(prefix + "runs/"):
                return {"state": "unknown", "reason": "exporter_state_has_no_base_manifest"}
        else:
            if not isinstance(run_id, str) or not run_id:
                return {"state": "unknown", "reason": "exporter_state_has_no_run"}
            manifest_key = (state.get("last_manifest_key") or f"{prefix}runs/{run_id}/manifest.json") if is_v2 else f"{prefix}runs/{run_id}/manifest.json"
        body = client.get_object(Bucket=bucket, Key=manifest_key)["Body"].read()
        manifest = json.loads(body)
        if is_v2:
            expected_sha = state.get("tip_manifest_sha256") if run_id else state.get("base_manifest_sha256")
            if hashlib.sha256(body).hexdigest() != expected_sha:
                return {"state": "unavailable", "reason": "manifest_sha_mismatch"}
        if is_v2:
            # In contract v2 the manifest is committed by the state pointer;
            # status.json is diagnostic and does not determine completeness.
            run_status = manifest.get("status", "unknown")
        else:
            run_prefix = f"{prefix}runs/{run_id}/"
            try:
                marker = json.loads(client.get_object(Bucket=bucket, Key=run_prefix + "status.json")["Body"].read())
                run_status = marker.get("status", "unknown")
            except Exception:
                run_status = "missing"
        return {"state": "available", "last_run_id": run_id,
                "tip_run_id": run_id if is_v2 else None,
                "epoch_id": state.get("epoch_id") if is_v2 else None,
                "base_manifest_sha256": state.get("base_manifest_sha256") if is_v2 else None,
                "revision": state.get("revision") if is_v2 else None,
                "run_status": run_status, "mode": manifest.get("mode"),
                "created_at": manifest.get("created_at"),
                "checked_at": datetime.now(timezone.utc).isoformat()}
    except Exception as exc:
        return {"state": "unavailable", "reason": type(exc).__name__,
                "checked_at": datetime.now(timezone.utc).isoformat()}


def cached_monitor_stats() -> dict[str, object]:
    # Share one expensive RDF query sequence across browser sessions.
    client = create_store_client()
    client.timeout = max(client.timeout, 180)
    with OVERVIEW_LOCK:
        if not OVERVIEW_STORE["busy"] and time.monotonic() - OVERVIEW_STORE["at"] > 300:
            OVERVIEW_STORE["busy"] = True
            def refresh():
                started = time.monotonic()
                try:
                    data = client.monitor_stats()
                    data["query_seconds"] = round(time.monotonic() - started, 3)
                except (HTTPError, URLError, TimeoutError, ValueError, KeyError, OSError):
                    data = {"available": False, "backend": client.backend,
                            "backend_name": client.backend_name, "error": "store_unavailable",
                            "checked_at": datetime.now(timezone.utc).isoformat()}
                finally:
                    with OVERVIEW_LOCK:
                        if "data" in locals():
                            OVERVIEW_STORE["data"] = data
                        OVERVIEW_STORE["at"] = time.monotonic()
                        OVERVIEW_STORE["busy"] = False
            threading.Thread(target=refresh, daemon=True).start()
        return dict(OVERVIEW_STORE["data"] or {"available": False, "backend_name": client.backend_name,
                                              "error": "store_query_pending"})

def get_overview() -> dict[str, object]:
    store = cached_monitor_stats()
    sync = loader_status()
    exporter = exporter_status()
    checkpoint_run = sync.get("last_run_id", sync.get("applied_tip_run_id"))
    exporter_run = exporter.get("last_run_id")
    if exporter.get("state") == "available" and exporter.get("run_status") == "complete":
        has_checkpoint_pointer = "last_run_id" in sync or "applied_tip_run_id" in sync
        sync["caught_up"] = checkpoint_run == exporter_run if has_checkpoint_pointer else None
        if exporter.get("epoch_id"):
            sync["caught_up"] = (sync["caught_up"] and sync.get("epoch_id") == exporter["epoch_id"]
                                 and sync.get("base_manifest_sha256") == exporter.get("base_manifest_sha256"))
        sync["exporter_run_id"] = exporter_run
        sync["exporter_run_status"] = exporter.get("run_status")
    return {"sync": sync, "exporter": exporter, "store": store,
            "checked_at": datetime.now(timezone.utc).isoformat()}


def get_stats() -> tuple[int, dict]:
    global STATS_CACHE
    with STATS_CACHE_LOCK:
        if STATS_CACHE is None:
            client = create_store_client()
            identity = json.dumps([client.backend, client.query_url, client.graph_prefix])
            STATS_CACHE = StatsCache(
                Path(os.environ.get("STATS_CACHE_PATH", "/tmp/semantic-bi-stats.json")),
                identity, client.stats,
                int(os.environ.get("STATS_REFRESH_SECONDS", "600")),
                int(os.environ.get("STATS_RETRY_SECONDS", "60")),
            )
        cache = STATS_CACHE
    return cache.get()


class Handler(BaseHTTPRequestHandler):
    server_version = "SemanticBIGraphDashboard/1.0"

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path in {"/", "/index.html"}:
            self._send_file(ROOT / "static" / "index.html", "text/html; charset=utf-8")
        elif path.startswith("/api/audit/"):
            try:
                from audit_reports import api
            except ImportError:
                from pipelines.bitrix24.audit.reports import api
            try:
                root = os.environ.get("AUDIT_REPORT_DIR", "/var/lib/semantic-bi/audit-reports")
                query = parse_qs(urlsplit(self.path).query)
                limit = int(query.get("limit", ["30"])[0])
                identity = {"repository": os.environ.get("GRAPHDB_REPOSITORY"),
                            "portal_id": os.environ.get("S3_PORTAL_ID")}
                current = loader_status()
                identity.update({k: current.get(k) for k in ("epoch_id", "base_manifest_sha256")})
                data = api(root, path, limit, identity)
                self._send(200, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            except (OSError, ValueError, KeyError, TypeError):
                self._send(404, b'{"error":"audit_unavailable"}', "application/json; charset=utf-8")
        elif path == "/api/stats":
            try:
                status, payload = get_stats()
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(status, body, "application/json; charset=utf-8")
            except (HTTPError, URLError, TimeoutError, ValueError, KeyError, OSError) as exc:
                # Do not return RDF-store error bodies or credentials to the browser.
                message = "RDF-хранилище недоступно или отклонило SPARQL-запрос"
                self._send(502, json.dumps({"error": message}, ensure_ascii=False).encode(), "application/json; charset=utf-8")
                self.log_error("RDF-store stats query failed (%s)", type(exc).__name__)
        elif path == "/api/status":
            try:
                body = json.dumps(get_overview(), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except (HTTPError, URLError, TimeoutError, ValueError, KeyError, OSError) as exc:
                self._send(502, json.dumps({"error": "Ошибка чтения состояния RDF-хранилища"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                self.log_error("RDF-store monitor query failed (%s)", type(exc).__name__)
        else:
            self._send(404, b"Not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        self._send(405, b"Read-only dashboard", "text/plain; charset=utf-8")

    def do_PUT(self) -> None:  # noqa: N802
        self._send(405, b"Read-only dashboard", "text/plain; charset=utf-8")

    def do_DELETE(self) -> None:  # noqa: N802
        self._send(405, b"Read-only dashboard", "text/plain; charset=utf-8")

    def _send_file(self, path: Path, content_type: str) -> None:
        self._send(200, path.read_bytes(), content_type)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.log_date_time_string()} {self.address_string()} {fmt % args}")


def main() -> None:
    load_dotenv()
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    port = int(os.environ.get("DASHBOARD_PORT", "8080"))
    server = ThreadingHTTPServer((host, port), Handler)
    store = create_store_client()
    print(f"Dashboard: http://{host}:{port} (read-only; RDF store: {store.backend_name})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping dashboard")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
