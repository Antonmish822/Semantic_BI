"""Atomic publication and restricted access to public audit reports."""
import json
import os
import re
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

ID = re.compile(r"daily-\d{8}T\d{6}Z-[a-f0-9]{8}")
STATUSES = ("ok", "pending", "mismatch", "incomplete", "error")
MAX_BYTES = 1024 * 1024

def now():
    return datetime.now(timezone.utc)

def stamp(dt=None):
    return (dt or now()).isoformat().replace("+00:00", "Z")

def parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def validate(report):
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        raise ValueError("schema")
    if not ID.fullmatch(str(report.get("audit_id", ""))) or report.get("status") not in STATUSES:
        raise ValueError("identity")
    for key in ("started_at", "finished_at"):
        if parse(report[key]).tzinfo is None:
            raise ValueError("timestamp")
    if not isinstance(report.get("checks"), list) or not isinstance(report.get("target"), dict):
        raise ValueError("schema")
    return report

def atomic(path, data, immutable=False):
    path = Path(path)
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_BYTES:
        raise ValueError("size")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        if immutable:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        d = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def read(root, parts):
    # Open each component without following symlinks.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        import stat
        with os.fdopen(child, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("file")
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("size")
        return json.loads(raw)
    finally:
        os.close(fd)

def report_at(root, audit_id=None):
    if audit_id is not None:
        if not ID.fullmatch(audit_id):
            raise ValueError("id")
        report = validate(read(root, ["history", audit_id + ".json"]))
        if report["audit_id"] != audit_id:
            raise ValueError("identity")
        return report
    report = validate(read(root, ["latest.json"]))
    return report

def publish(root, report):
    validate(report)
    root = Path(root)
    (root / "history").mkdir(exist_ok=True)
    atomic(root / "history" / (report["audit_id"] + ".json"), report, True)
    atomic(root / "latest.json", report)
    cutoff = now() - timedelta(days=30)
    for p in (root / "history").glob("*.json"):
        try:
            if ID.fullmatch(p.stem) and parse(report_at(root, p.stem)["finished_at"]) < cutoff:
                p.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            pass

def api(root, path, limit=30, identity=None):
    if path.startswith("/api/audit/runs/"):
        return report_at(root, path.removeprefix("/api/audit/runs/"))
    if path == "/api/audit/history":
        rows = []
        try:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                h = os.open("history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    names = os.listdir(h)
                finally:
                    os.close(h)
            finally:
                os.close(fd)
            for name in names:
                if not name.endswith(".json") or not ID.fullmatch(name[:-5]):
                    continue
                try:
                    r = report_at(root, name[:-5])
                    if parse(r["finished_at"]) >= now() - timedelta(days=30):
                        rows.append({k: r.get(k) for k in ("audit_id", "status", "started_at", "finished_at", "target")})
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        except FileNotFoundError:
            pass
        return {"runs": sorted(rows, key=lambda x: x["finished_at"], reverse=True)[:max(1, min(30, limit))]}
    if path != "/api/audit/status":
        raise ValueError("path")
    result = {"status": "unknown", "latest": None, "running": None}
    try:
        r = report_at(root)
        result["latest"] = r
        age = (now() - parse(r["finished_at"])).total_seconds()
        result.update(status=r["status"] if age <= 26 * 3600 else "stale", age_seconds=max(0, int(age)),
                      next_scheduled_at=r.get("next_scheduled_at"))
        if identity and any(r["target"].get(k) != v for k, v in identity.items() if v):
            result.update(status="stale", reason="target_identity")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        result["reason"] = "invalid_report"
    try:
        running = read(root, ["running.json"])
        if isinstance(running, dict) and ID.fullmatch(str(running.get("audit_id", ""))):
            if (now() - parse(running["heartbeat_at"])).total_seconds() < 180:
                result["running"] = {k: running.get(k) for k in ("audit_id", "started_at", "heartbeat_at")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return result
