"""Local spool for event items that could not be written to PostgreSQL.

Audit 2026-11 (A5): after the adapter retry budget a failed write used to be
dropped. The spool persists a JSON record under ``<image_dir>/pg_spool/<adapter>/``
and replays it once the connection recovers.

Records are JSON, never pickle. Legacy ``*.pkl`` files are moved to quarantine
and are not loaded. The byte budget includes JPEG attachments. Refuse new
records before evicting any unacknowledged operation.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from evileye.core.logger import get_module_logger

_SPOOL_DIR_NAME = "pg_spool"
DEFAULT_MAX_SPOOL_BYTES = 200 * 1024 * 1024
DEFAULT_REPLAY_BURST = 200
_STOP_REPLAY = frozenset({"OperationalError", "InterfaceError"})
_QUARANTINE_ERRORS = frozenset(
    {"ValueError", "TypeError", "DataError", "ProgrammingError", "IntegrityError"}
)


class SpoolRecord(dict):
    """JSON metadata plus unpublished attachments owned by one append."""

    def __init__(self, **fields):
        super().__init__(v=2, operation_id=str(uuid.uuid4()), **fields)
        self.blobs: dict[str, bytes] = {}

    def add_image(self, image) -> str:
        import cv2

        ok, encoded = cv2.imencode(".jpg", image)
        if not ok:
            raise OSError("could not encode spool image")
        relative = f"blobs/{uuid.uuid4().hex}.jpg"
        self.blobs[relative] = encoded.tobytes()
        return relative


class PgSpool:
    def __init__(
        self,
        image_dir: str | Path,
        *,
        namespace: str = "default",
        max_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
        logger=None,
    ):
        safe_namespace = "".join(
            ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in str(namespace or "default")
        ) or "default"
        self.root = Path(image_dir) / _SPOOL_DIR_NAME / safe_namespace
        self.quarantine = Path(image_dir) / _SPOOL_DIR_NAME / "quarantine"
        self.max_bytes = max(0, int(max_bytes))
        self.logger = logger or get_module_logger("db.pg_spool")
        self._lock = threading.RLock()
        self._replay_lock = threading.Lock()
        self.rejected = 0
        self.quarantined = 0
        self.cleanup_failures = 0
        self.last_reject: Optional[str] = None

    def append(self, record: dict[str, Any]) -> bool:
        """Persist one JSON record. False when the spool refuses it."""
        with self._lock:
            accepted = self._append_locked(record)
            if not accepted:
                self.rejected += 1
            return accepted

    def _append_locked(self, record: dict[str, Any]) -> bool:
        self.last_reject = None
        if not isinstance(record, dict):
            self.last_reject = "encode"
            self.logger.error("pg_spool: refused non-dict record")
            return False
        try:
            payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            self.last_reject = "encode"
            self.logger.error("pg_spool: record is not JSON-serializable: %s", exc)
            return False
        blobs = getattr(record, "blobs", {})
        incoming = len(payload) + sum(map(len, blobs.values()))
        created = []
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.max_bytes and incoming + self._used_bytes() > self.max_bytes:
                self.last_reject = "budget"
                self.logger.error("pg_spool: budget exhausted, refusing new record")
                return False
            if blobs:
                (self.root / "blobs").mkdir(exist_ok=True)
            for relative, image in blobs.items():
                self._write_new(self.blob_path(relative), image, created)
            name = f"{time.time_ns()}-{uuid.uuid4().hex}"
            temporary = self.root / (name + ".tmp")
            self._write_new(temporary, payload, created)
            temporary.replace(self.root / (name + ".json"))
            return True
        except (OSError, ValueError) as exc:
            self.last_reject = "io"
            self.logger.error("pg_spool: failed to append: %s", exc)
            for path in created:
                self._remove(path)
            return False

    @staticmethod
    def _write_new(path, payload, created):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created.append(path)
        with os.fdopen(fd, "wb") as stream:
            if stream.write(payload) != len(payload):
                raise OSError("short spool write")
            stream.flush()
            os.fsync(stream.fileno())

    def blob_path(self, relative: str) -> Path:
        name = Path(relative)
        if (len(name.parts) != 2 or name.parts[0] != "blobs"
                or name.suffix.lower() not in {".jpg", ".jpeg"} or ":" in name.name):
            raise ValueError("invalid spool attachment path")
        path = self.root / name
        if path.resolve().parent != self.root.resolve() / "blobs" or path.is_symlink():
            raise ValueError("spool attachment outside namespace")
        return path

    def _used_bytes(self):
        total = 0
        for directory in (self.root, self.root / "blobs"):
            try:
                with os.scandir(directory) as entries:
                    total += sum(e.stat().st_size for e in entries if e.is_file())
            except FileNotFoundError:
                continue
        return total

    def _remove(self, path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            self.cleanup_failures += 1
            self.logger.warning("pg_spool: could not remove %s: %s", path.name, exc)
            return False

    def _references(self, record):
        images = (record.get("images") or {}).values()
        return {self.blob_path(name) for name in (*images, record.get("image_file")) if name}

    def _cleanup_released(self, released):
        # Never sweep orphan files. Only consider references from acknowledged
        # records and keep everything on any ambiguity, including quarantine.
        if not released:
            return
        try:
            for directory, prefix in ((self.root, ""), (self.quarantine, self.root.name + "-")):
                try:
                    for path in directory.iterdir():
                        if path.name.startswith(prefix) and path.suffix == ".json":
                            record = json.loads(path.read_text(encoding="utf-8"))
                            released.difference_update(self._references(record))
                except FileNotFoundError:
                    if directory.exists():
                        return
            for path in released:
                self._remove(path)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self.cleanup_failures += 1
            self.logger.warning("pg_spool: keeping attachments, reference check failed: %s", exc)

    def _files_oldest_first(self) -> list[Path]:
        try:
            return sorted(
                (path for path in self.root.glob("*.json") if path.is_file()),
                key=lambda path: path.name,
            )
        except OSError:
            return []

    def _legacy_pickles(self) -> list[Path]:
        try:
            return sorted(path for path in self.root.glob("*.pkl") if path.is_file())
        except OSError:
            return []

    def has_pending(self) -> bool:
        try:
            with os.scandir(self.root) as entries:
                return any(e.name.endswith((".json", ".pkl")) and e.is_file() for e in entries)
        except FileNotFoundError:
            return False

    def pending_count(self) -> int:
        with self._lock:
            return len(self._files_oldest_first()) + len(self._legacy_pickles())

    def _quarantine(self, path: Path) -> None:
        try:
            self.quarantine.mkdir(parents=True, exist_ok=True)
            target = self.quarantine / f"{path.parent.name}-{path.name}"
            path.replace(target)
        except OSError as exc:
            self.logger.error("pg_spool: cannot quarantine %s: %s", path.name, exc)
            return
        self.quarantined += 1
        self.logger.error("pg_spool: quarantined %s", path.name)

    def replay(
        self,
        processor: Callable[[Any], Any],
        *,
        max_items: int = DEFAULT_REPLAY_BURST,
        on_ack: Optional[Callable[[dict], None]] = None,
    ) -> int:
        """Process in order. A failure or explicit False leaves the record pending."""
        replayed = 0
        released = set()
        # Never hold the append lock across a database round trip.
        with self._replay_lock:
            for path in self._legacy_pickles():
                self._quarantine(path)
            for path in self._files_oldest_first()[:max_items]:
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(record, dict):
                        raise ValueError("invalid spool record")
                    if record.get("kind") in {"sql", "deferred"} and record.get("v", 1) == 1:
                        # Give old records a stable identity across restarts.
                        key = f"{self.root.name}/{path.name}"
                        record["operation_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
                    refs = self._references(record)
                except OSError:
                    break
                except (TypeError, AttributeError, ValueError):
                    self._quarantine(path)
                    continue
                try:
                    if processor(record) is False:
                        break
                except Exception as exc:
                    if type(exc).__name__ in _QUARANTINE_ERRORS:
                        self._quarantine(path)
                        continue
                    if type(exc).__name__ not in _STOP_REPLAY:
                        self.logger.warning("pg_spool: replay paused: %s", type(exc).__name__)
                    break
                with self._lock:
                    if not self._remove(path):
                        break
                    released.update(refs)
                replayed += 1
                if on_ack:
                    on_ack(record)
            with self._lock:
                self._cleanup_released(released)
        return replayed
