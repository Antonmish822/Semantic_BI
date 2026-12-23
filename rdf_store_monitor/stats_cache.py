"""Single-flight, persistent cache for dashboard statistics."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable


class StatsCache:
    def __init__(self, path: Path, identity: str, calculate: Callable[[], dict],
                 refresh_seconds: int = 600, retry_seconds: int = 60):
        if refresh_seconds <= 0 or retry_seconds <= 0:
            raise ValueError("Cache intervals must be positive")
        self.path = path
        self.identity = hashlib.sha256(identity.encode()).hexdigest()
        self.calculate = calculate
        self.refresh_seconds = refresh_seconds
        self.retry_seconds = retry_seconds
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.payload = None
        self.saved_at = 0.0
        self.refreshing = False
        self.failed = False
        self._load()

    def _load(self) -> None:
        try:
            with self.path.open(encoding="utf-8") as f:
                data = json.load(f)
            payload = data["payload"]
            if (data["version"] != 1 or data["identity"] != self.identity
                    or not isinstance(payload, dict)
                    or not all(k in payload for k in ("total_graphs", "by_type", "by_date", "updated_at"))):
                return
            saved_at = float(data["saved_at"])
            if 0 < saved_at <= time.time():
                self.payload, self.saved_at = payload, saved_at
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def _save(self, payload: dict, saved_at: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             delete=False) as f:
                name = f.name
                json.dump({"version": 1, "identity": self.identity, "saved_at": saved_at,
                           "payload": payload}, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
        finally:
            if name:
                Path(name).unlink(missing_ok=True)

    def _worker(self) -> None:
        delay = max(0.0, self.refresh_seconds - (time.time() - self.saved_at)) if self.payload else 0
        while not self.stop_event.wait(delay):
            with self.lock:
                self.refreshing = True
            try:
                payload = self.calculate()
                if self.stop_event.is_set():
                    return
                saved_at = time.time()
                # Keep the new result available even if the cache volume is unwritable.
                try:
                    self._save(payload, saved_at)
                except OSError as exc:
                    print(f"Stats cache persistence failed ({type(exc).__name__})", flush=True)
                with self.lock:
                    self.payload, self.saved_at, self.failed = payload, saved_at, False
                delay = self.refresh_seconds
            except Exception as exc:
                print(f"Stats refresh failed ({type(exc).__name__})", flush=True)
                with self.lock:
                    self.failed = True
                delay = self.retry_seconds
            finally:
                with self.lock:
                    self.refreshing = False

    def get(self) -> tuple[int, dict]:
        with self.lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._worker, daemon=True, name="stats-refresh")
                self.thread.start()
            if self.payload is None:
                return (503 if self.failed else 202), {
                    "state": "retrying" if self.failed else "calculating",
                    "retry_after_seconds": self.retry_seconds if self.failed else 5,
                }
            stale = time.time() - self.saved_at >= self.refresh_seconds
            return 200, {**self.payload, "state": "stale" if stale else "ready",
                         "stale": stale, "refreshing": self.refreshing}

    def close(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)
