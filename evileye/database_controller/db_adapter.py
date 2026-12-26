from __future__ import annotations

import datetime
import uuid
import psycopg2
from dataclasses import dataclass
from .pg_spool import PgSpool, SpoolRecord
from typing import Any, Optional, Dict
from ..core.base_class import EvilEyeBase
from ..core.interfaces import IDatabaseAdapter
from .database_controller_pg import DatabaseControllerPg
from .database_error_handler import DatabaseErrorHandler
import time
from threading import Lock, Thread, current_thread
from queue import Queue, Empty, Full
from abc import abstractmethod, ABC


def _render_sql(query: Any) -> Optional[str]:
    """Render a psycopg2 SQL composable without a live connection."""
    name = type(query).__name__
    if name == "SQL":
        return str(getattr(query, "string", ""))
    if name == "Identifier":
        parts = getattr(query, "strings", None) or (getattr(query, "string", ""),)
        return ".".join('"' + str(part).replace('"', '""') + '"' for part in parts)
    if name == "Placeholder":
        return "%s"
    sequence = getattr(query, "seq", None)
    if sequence is None:
        return None
    rendered = [_render_sql(part) for part in sequence]
    if any(part is None for part in rendered):
        return None
    return "".join(rendered)


def _spool_value_supported(value: Any) -> bool:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return True
    if isinstance(value, (datetime.datetime, datetime.date)):
        return True
    if isinstance(value, dict):
        return all(_spool_value_supported(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_spool_value_supported(item) for item in value)
    return False


def _spool_event_class(event_type: str):
    if not event_type or event_type == "dict":
        return None
    from evileye.events_detectors.alarm_event import AlarmEvent
    from evileye.events_detectors.event_attribute import AttributeEvent
    from evileye.events_detectors.event_cameras import CameraEvent
    from evileye.events_detectors.event_schedule_alarm import ScheduleAlarmEvent
    from evileye.events_detectors.event_system import SystemEvent
    from evileye.events_detectors.event_zone import ZoneEvent

    return {
        "ZoneEvent": ZoneEvent,
        "ScheduleAlarmEvent": ScheduleAlarmEvent,
        "AttributeEvent": AttributeEvent,
        "CameraEvent": CameraEvent,
        "SystemEvent": SystemEvent,
        "AlarmEvent": AlarmEvent,
    }.get(event_type)


@dataclass(frozen=True)
class PendingWrite:
    item: tuple
    operation_id: str


class DatabaseAdapterBase(EvilEyeBase, ABC):
    # Distinguishes PostgreSQL adapters from JSON journal adapters in shared
    # code paths (table-name collection, spooling). Audit 2026-11 (D2).
    storage_backend: str = "postgres"

    def __init__(self, db_controller: DatabaseControllerPg):
        super().__init__()
        self.db_controller: DatabaseControllerPg = db_controller
        self.db_params: Dict[str, Any] = self.db_controller.get_params()
        self.cameras_params: Dict[str, Any] = self.db_controller.get_cameras_params()
        self.query_thread: Optional[Thread] = None
        self.run_flag: bool = False
        self._closing = False
        self._lifecycle_lock = Lock()
        self.stop_timeout_secs = 5.0
        self.shutdown_timeouts = 0
        self.queue_maxsize = 1024
        self.queue_in: Queue = Queue(maxsize=self.queue_maxsize)
        self.queue_failures = 0
        self.enqueue_rejections = 0
        self.terminal_write_failures = 0
        self.processed_items = 0
        self.degraded = False
        self.last_error: Optional[str] = None
        self.table_name: Optional[str] = None
        self.event_name: Optional[str] = None
        # Батчинг: размер батча и таймаут для сбора запросов (секунды)
        self.batch_size: int = 10  # По умолчанию батчинг отключен (batch_size=1 означает обработку по одному)
        self.batch_timeout: float = 0.1  # Максимальное время ожидания для формирования батча
        # Обработчик ошибок
        self.error_handler: DatabaseErrorHandler = DatabaseErrorHandler(logger=self.logger)
        # Local spool for items that exhaust the retry budget (audit A5).
        # Only PostgreSQL adapters spill to disk; the JSON journal is already
        # file-based.
        self._spool = None
        self._spool_lock = Lock()
        self._operation_id = None
        self._next_replay = 0.0
        self._media_failed = False
        self.preview_write_failures = 0
        self.frame_write_failures = 0
        self._spooled_items = 0
        self._replayed_items = 0
        self._pending_write = None
        # A long objects queue cannot be inserted before process exit. Spill
        # it to pg_spool instead of leaving it in memory when the pool closes.
        self._spill_on_stop = False

    def _ensure_spool(self):
        if self._spool is not None:
            return self._spool
        if self.storage_backend != "postgres":
            return None

        image_dir = "EvilEyeData"
        try:
            image_dir = str(self.db_params.get("image_dir") or image_dir)
        except Exception:
            pass
        namespace = self.event_name or self.__class__.__name__
        with self._spool_lock:
            if self._spool is None:
                self._spool = PgSpool(image_dir, namespace=namespace, logger=self.logger)
        return self._spool

    def set_params_impl(self) -> None:
        self.table_name = self.params['table_name']
        queue_maxsize = int(self.params.get('queue_maxsize', self.queue_maxsize))
        if queue_maxsize < 1:
            raise ValueError('queue_maxsize must be a positive integer')
        if queue_maxsize != self.queue_maxsize:
            if not self.queue_in.empty() or self.run_flag:
                raise RuntimeError('queue_maxsize cannot change while the adapter is active')
            self.queue_maxsize = queue_maxsize
            self.queue_in = Queue(maxsize=queue_maxsize)
        # Параметры батчинга (опционально)
        self.batch_size = self.params.get('batch_size', 10)
        self.batch_timeout = self.params.get('batch_timeout', 0.1)

    def get_params_impl(self) -> Dict[str, Any]:
        params: Dict[str, Any] = dict()
        params['table_name'] = self.table_name
        params['queue_maxsize'] = self.queue_maxsize
        return params

    def init_impl(self) -> None:
        pass

    def get_event_name(self) -> Optional[str]:
        return self.event_name

    def get_table_name(self) -> Optional[str]:
        return self.table_name

    def start(self) -> None:
        with self._lifecycle_lock:
            thread = self.query_thread
            if thread is not None and thread.is_alive():
                if self.run_flag and not self._closing:
                    return
                raise RuntimeError(
                    "Cannot restart database adapter while its previous worker is still stopping"
                )
            self.run_flag = True
            self._closing = False
            if thread is None or thread.ident is not None:
                self.query_thread = Thread(
                    target=self._execute_query,
                    name=f"DatabaseAdapter-{self.event_name or self.__class__.__name__}",
                )
            self.query_thread.start()

    def stop(self) -> None:
        try:
            pending_now = self.queue_in.qsize()
        except Exception:
            pending_now = 0
        # A handful of rows still go through Postgres. A long backlog is
        # written to the local spool so shutdown does not drop it.
        spill = (
            self.storage_backend == "postgres"
            and isinstance(pending_now, int)
            and pending_now >= 32
        )
        with self._lifecycle_lock:
            self._spill_on_stop = spill
            self._closing = True
            self.run_flag = False
            thread = self.query_thread
            try:
                pending = self.queue_in.qsize()
            except Exception:
                pending = "unknown"
        if spill and isinstance(pending, int) and pending > 0:
            self.logger.info(
                "Database adapter '%s' spilling %s queued items to pg_spool on stop",
                self.event_name,
                pending,
            )

        if thread is None or not thread.is_alive():
            if self.storage_backend == "postgres" and (pending or self._pending_write):
                self._drain_queue_to_spool()
                return
            if pending:
                error = RuntimeError(
                    f"database adapter has {pending} pending items but no running worker"
                )
                self._record_failure(
                    "shutdown with pending items",
                    error,
                    category="terminal_write",
                )
            return
        if thread is current_thread():
            return

        join_timeout = self.stop_timeout_secs
        if self._spill_on_stop and isinstance(pending, int):
            join_timeout = min(45.0, max(self.stop_timeout_secs, pending * 0.02))
        thread.join(timeout=join_timeout)
        if self._spill_on_stop and not thread.is_alive():
            self._drain_queue_to_spool()
        if thread.is_alive():
            try:
                pending = self.queue_in.qsize()
            except Exception:
                pending = "unknown"
            self.shutdown_timeouts += 1
            self.degraded = True
            self.last_error = (
                "database adapter shutdown timed out; "
                f"worker_alive=true, pending_items={pending}"
            )
            self.logger.error(self.last_error)

    def default(self) -> None:
        pass

    def reset_impl(self) -> None:
        pass

    def release_impl(self) -> None:
        pass

    def _postgres_disconnected(self) -> bool:
        """True only for PostgreSQL adapters whose controller reports no connection.

        JSON journals must keep writing while PostgreSQL is down. They do not
        consult ``is_connected`` and they do not spill into ``pg_spool``.
        """
        if self.storage_backend != "postgres":
            return False
        controller = self.db_controller
        if controller is None or not hasattr(controller, "is_connected"):
            return False
        return not controller.is_connected()

    def _reject_if_closing(self, operation: str) -> None:
        if self._closing:
            exc = RuntimeError(
                "Database adapter worker is not running because the adapter is stopping"
            )
            self._record_failure(operation, exc, category="enqueue")
            raise exc

    def insert(self, data: Any) -> None:
        if self._postgres_disconnected():
            # Audit A5: defer to the local spool instead of losing the
            # event (previously: ConnectionError after 3 retries).
            if self._spool_deferred("insert", data):
                return
            exc = ConnectionError(f"Database adapter '{self.event_name}' is disconnected")
            self._record_failure('insert', exc, category='enqueue')
            raise exc
        # Serialize acceptance with stop(): work accepted before shutdown is drained,
        # and work arriving after shutdown is explicitly rejected.
        with self._lifecycle_lock:
            self._reject_if_closing("insert")
            self._insert_impl(data)

    def update(self, data: Any) -> None:
        if self._postgres_disconnected():
            # Audit A5: defer to the local spool instead of losing the event update.
            if self._spool_deferred("update", data):
                return
            exc = ConnectionError(f"Database adapter '{self.event_name}' is disconnected")
            self._record_failure('update', exc, category='enqueue')
            raise exc
        with self._lifecycle_lock:
            self._reject_if_closing("update")
            self._update_impl(data)

    def _spool_deferred(self, operation: str, event: Any) -> bool:
        """Spool an event accepted while the database is disconnected."""
        spool = self._ensure_spool()
        if spool is None:
            return False
        try:
            record = self._deferred_spool_record(operation, event)
        except Exception as exc:
            self.logger.error("Cannot serialize %s: %s", operation, type(exc).__name__)
            return False
        if record is not None and spool.append(record):
            self._after_accept(operation, event)
            self._spooled_items += 1
            self.degraded = True
            self.last_error = (
                f"{operation} deferred to pg_spool (database disconnected); "
                f"spooled={self._spooled_items}"
            )
            self.logger.warning(
                "Database adapter '%s' %s deferred to spool (database disconnected)",
                self.event_name,
                operation,
            )
            return True
        return False

    def get_db_params(self) -> Dict[str, Any]:
        return self.db_params

    def get_cameras_params(self) -> Dict[str, Any]:
        return self.cameras_params

    def _record_failure(
        self,
        operation: str,
        error: Exception,
        *,
        category: str = "enqueue",
    ) -> None:
        self.queue_failures += 1
        if category == "enqueue":
            self.enqueue_rejections += 1
        elif category == "terminal_write":
            self.terminal_write_failures += 1
        else:
            raise ValueError(f"Unknown database adapter failure category: {category}")
        self.degraded = True
        self.last_error = f"{operation}: {type(error).__name__}: {error}"
        self.logger.error(
            "Database adapter '%s' %s failed: %s",
            self.event_name,
            operation,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )

    def get_runtime_stats(self) -> dict[str, Any]:
        try:
            pending = self.queue_in.qsize()
        except Exception:
            pending = None
        return {
            "event_name": self.event_name,
            "queue_size": pending,
            "queue_maxsize": self.queue_maxsize,
            "pending_spill": int(self._pending_write is not None),
            "queue_failures": self.queue_failures,
            "enqueue_rejections": self.enqueue_rejections,
            "terminal_write_failures": self.terminal_write_failures,
            "processed_items": self.processed_items,
            "worker_alive": bool(self.query_thread and self.query_thread.is_alive()),
            "closing": self._closing,
            "shutdown_timeouts": self.shutdown_timeouts,
            "degraded": bool(self.degraded or getattr(self._spool, "quarantined", 0)
                             or getattr(self._spool, "cleanup_failures", 0)),
            "last_error": self.last_error,
            "spooled_items": self._spooled_items,
            "spool_rejections": getattr(self._spool, "rejected", 0),
            "spool_quarantined": getattr(self._spool, "quarantined", 0),
            "spool_cleanup_failures": getattr(self._spool, "cleanup_failures", 0),
            "preview_write_failures": self.preview_write_failures,
            "frame_write_failures": self.frame_write_failures,
            "replayed_items": self._replayed_items,
        }

    def _after_accept(self, operation, event):
        pass

    def _record_media_result(self, saved):
        preview, frame = saved
        if not (preview and frame):
            self._media_failed = True
            self.preview_write_failures += int(not preview)
            self.frame_write_failures += int(not frame)
            self._record_failure("save event images", OSError(
                f"preview_saved={preview}, frame_saved={frame}"), category="terminal_write")
        return saved

    def _save_json_images(self, event, image, preview_path, frame_path):
        from .event_image_paths import owner_from_event, write_owner_sidecar
        from .image_storage_service import ImageStorageService
        import os

        storage = getattr(self, "_image_storage", None) or ImageStorageService(self.image_dir, 320, 240)
        preview, frame = self._record_media_result(storage.save_image_simple(preview_path, frame_path, image))
        owner = owner_from_event(event)
        if preview:
            write_owner_sidecar(os.path.join(self.image_dir, preview_path), owner)
        if frame:
            write_owner_sidecar(os.path.join(self.image_dir, frame_path), owner)
        return preview_path if preview else "", frame_path if frame else ""

    def _checked_write(self, query, data):
        if self._operation_id and isinstance(self.db_controller, DatabaseControllerPg):
            return self.db_controller.write_once(self._operation_id, query, data)
        return self.db_controller.query_once(query, data)

    def _acknowledge(self, operation_id):
        if isinstance(self.db_controller, DatabaseControllerPg):
            self.db_controller.acknowledge_write(operation_id)

    def _execute_query(self) -> None:
        """One retry key per logical write, including a possible disk round trip."""
        while self.run_flag or not self.queue_in.empty() or self._pending_write:
            if self._pending_write is None:
                try:
                    entry = self.queue_in.get(timeout=0.1)
                except Empty:
                    if self.run_flag and self._spool_has_pending():
                        self._try_replay_spool()
                    continue
                pending = PendingWrite(entry, str(uuid.uuid4()))
            else:
                pending, self._pending_write = self._pending_write, None
            # A later UPDATE must not overtake an INSERT still on disk.
            spilling = self._spill_on_stop and self.storage_backend == "postgres"
            if not spilling and self._spool_has_pending():
                self._try_replay_spool()
                spilling = self._spool_has_pending()
            if spilling:
                if not self._spool_taken_queue_item(pending) and not self.run_flag:
                    return
                continue
            self._operation_id = pending.operation_id
            self._media_failed = False
            _, error = self.error_handler.execute_with_retry(
                lambda: self._process_queue_item(pending.item),
                max_retries=3,
                initial_delay=0.1,
                max_delay=0.5,
            )
            self._operation_id = None
            if error is not None:
                self._record_failure('queued write', error, category='terminal_write')
                if isinstance(error, (psycopg2.OperationalError, psycopg2.InterfaceError,
                                      ConnectionError)):
                    if not self._spool_taken_queue_item(pending) and not self.run_flag:
                        return
                continue
            self.processed_items += 1
            self._acknowledge(pending.operation_id)

    def _try_replay_spool(self) -> None:
        spool = self._ensure_spool()
        if spool is None:
            return
        if time.monotonic() < self._next_replay or not spool.has_pending():
            return
        replayed = spool.replay(self._replay_spool_item,
                                on_ack=lambda record: self._acknowledge(record["operation_id"]))
        self._next_replay = 0 if replayed else time.monotonic() + 1.0
        if replayed:
            self._replayed_items += replayed
            self.processed_items += replayed
            self.logger.info(
                "Database adapter '%s' replayed %d spooled items (%d pending)",
                self.event_name,
                replayed,
                spool.pending_count(),
            )

    def _spool_has_pending(self) -> bool:
        spool = self._ensure_spool()
        if spool is None:
            return False
        try:
            return spool.has_pending()
        except Exception:
            return False

    def _replay_spool_item(self, record):
        if record.get("v", 1) not in (1, 2):
            raise ValueError("unsupported spool version")
        if record.get("kind") == "deferred":
            event = self._event_from_spool_record(record)
            item = self._prepare_deferred(record["op"], event)
        elif record.get("kind") == "sql":
            item = self._queue_item_from_spool_record(record)
        else:
            raise ValueError("unsupported spool record")
        if item is None:
            raise ValueError("deferred operation did not produce SQL")
        self._operation_id = str(uuid.UUID(str(record.get("operation_id"))))
        self._media_failed = False
        try:
            self._process_queue_item(item)
            # Keep the original attachments if post-commit image persistence
            # failed. The receipt allows another try without re-running SQL.
            return not self._media_failed
        finally:
            self._operation_id = None

    def _prepare_deferred(self, operation, event):
        raise ValueError("adapter does not implement synchronous replay")

    def _deferred_spool_record(self, operation: str, event: Any):
        record = SpoolRecord(kind="deferred", adapter=self.event_name, op=operation,
                             event_type="dict" if isinstance(event, dict) else type(event).__name__,
                             fields={}, images={})
        if isinstance(event, dict):
            record["fields"] = self._json_ready(event)
            return record
        for name, value in vars(event).items():
            image = self._ndarray_of(value)
            if image is not None:
                record["images"][name] = record.add_image(image)
                continue
            encoded = self._encode_spool_object(value)
            if encoded is not None:
                record["fields"][name] = encoded
            elif _spool_value_supported(value):
                record["fields"][name] = self._json_ready(value)
        return record

    def _ndarray_of(self, value: Any):
        image = getattr(value, "image", None)
        if image is not None and hasattr(image, "shape"):
            return image
        if hasattr(value, "shape") and hasattr(value, "dtype"):
            return value
        return None

    def _encode_spool_object(self, value: Any) -> Optional[dict[str, Any]]:
        from evileye.events_detectors.zone import Zone
        from evileye.events_detectors.zone import ZoneForm

        if not isinstance(value, Zone):
            return None
        form = value.zone_form.value if isinstance(value.zone_form, ZoneForm) else None
        return {
            "__zone": {
                "source_id": value.source_id,
                "coords": self._json_ready(value.get_coords()),
                "zone_form": form,
                "is_active": bool(value.is_active),
                "id": value.id,
            }
        }

    def _json_ready(self, value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, datetime.datetime):
            return {"__dt": value.isoformat()}
        if isinstance(value, datetime.date):
            return {"__date": value.isoformat()}
        adapted = getattr(value, "adapted", None)
        if adapted is not None and adapted is not value:
            return {"__pg_json": self._json_ready(adapted)}
        if hasattr(value, "tolist"):
            return self._json_ready(value.tolist())
        if isinstance(value, dict):
            return {str(key): self._json_ready(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._json_ready(item) for item in value]
        raise TypeError(f"unsupported SQL parameter: {type(value).__name__}")

    def _restore_json(self, value: Any) -> Any:
        if isinstance(value, dict) and set(value) == {"__pg_json"}:
            from psycopg2.extras import Json
            return Json(self._restore_json(value["__pg_json"]))
        if isinstance(value, dict) and set(value) == {"__zone"}:
            from evileye.events_detectors.zone import Zone

            spec = value["__zone"]
            coords = self._restore_json(spec.get("coords"))
            zone = Zone(
                spec.get("source_id"),
                coords,
                spec.get("zone_form"),
                bool(spec.get("is_active")),
            )
            if spec.get("id") is not None:
                zone.id = spec.get("id")
            return zone
        if isinstance(value, dict) and set(value) == {"__dt"}:
            return datetime.datetime.fromisoformat(value["__dt"])
        if isinstance(value, dict) and set(value) == {"__date"}:
            return datetime.date.fromisoformat(value["__date"])
        if isinstance(value, dict):
            return {key: self._restore_json(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._restore_json(item) for item in value]
        return value

    def _event_from_spool_record(self, record: dict[str, Any]) -> Any:
        fields = self._restore_json(record.get("fields") or {})
        if record.get("event_type") == "dict":
            return fields
        event_type = str(record.get("event_type") or "")
        cls = _spool_event_class(event_type)
        if cls is None:
            raise ValueError(f"unknown spooled event type {event_type}")
        event = object.__new__(cls)
        for name, value in fields.items():
            setattr(event, name, value)
        for name, relative in (record.get("images") or {}).items():
            setattr(event, name, self._load_spool_image(str(relative)))
        return event

    def _load_spool_image(self, relative: str):
        spool = self._ensure_spool()
        if spool is None:
            return None
        import cv2
        path = spool.blob_path(relative)
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            raise OSError("unavailable spool attachment")
        return type("SpoolFrame", (), {"image": image})()

    def _spool_taken_queue_item(self, pending: PendingWrite) -> bool:
        """Keep at most one item in flight while storage is unavailable."""
        try:
            record = self._queue_item_spool_record(pending.item)
            spool = self._ensure_spool()
            if record is not None and spool is not None:
                record["operation_id"] = pending.operation_id
                if spool.append(record):
                    self._spooled_items += 1
                    return True
        except Exception as exc:
            self.logger.error("Failed to prepare queued item: %s", type(exc).__name__)
        # Producers may already have filled the free queue slot. Own just one
        # additional in-flight item and try the database again on the next pass.
        self._pending_write = pending
        self._record_failure(
            "spill queued item", RuntimeError("queued write retained in memory, spool unavailable"),
            category="terminal_write",
        )
        if self.run_flag:
            time.sleep(0.5)
        return False

    def _drain_queue_to_spool(self) -> None:
        while True:
            if self._pending_write is not None:
                pending, self._pending_write = self._pending_write, None
            else:
                try:
                    item = self.queue_in.get_nowait()
                except Empty:
                    return
                pending = PendingWrite(item, str(uuid.uuid4()))
            if not self._spool_taken_queue_item(pending):
                return

    def _queue_item_spool_record(self, item: Any) -> Optional[dict[str, Any]]:
        if not isinstance(item, tuple) or len(item) not in (2, 6, 7):
            return None
        query, data = item if len(item) == 2 else item[1:3]
        sql_text = query if isinstance(query, str) else _render_sql(query)
        if not sql_text:
            return None
        record = SpoolRecord(kind="sql", adapter=self.event_name, sql=sql_text,
                             params=self._redact_params(self._json_ready(list(data))),
                             shape="simple" if len(item) == 2 else "event")
        if len(item) >= 6:
            pixels = self._ndarray_of(item[5])
            record.update(query_type=str(item[0]), preview_path=item[3], frame_path=item[4],
                          image_file=record.add_image(pixels) if pixels is not None else None)
        if len(item) == 7:
            record["box"] = self._json_ready(item[6])
        return record

    def _redact_params(self, params: Any) -> Any:
        if not isinstance(params, list):
            return params
        from evileye.utils.camera_event_label import media_url_without_credentials

        redacted = []
        for value in params:
            if isinstance(value, str) and "://" in value and "@" in value:
                redacted.append(media_url_without_credentials(value))
            else:
                redacted.append(value)
        return redacted

    def _queue_item_from_spool_record(self, record: dict[str, Any]):
        if not record.get("sql") or record.get("shape") not in {"simple", "event"}:
            raise ValueError("incomplete spool record")
        params = self._restore_json(record.get("params") or [])
        if record.get("shape") == "simple":
            if record.get("v", 1) == 1 and self.event_name == "AlarmEvent" and len(params) > 7:
                from psycopg2.extras import Json
                params[7] = Json(params[7])
            return (record.get("sql"), params)
        image = None
        if record.get("image_file"):
            image = self._load_spool_image(str(record["image_file"]))
        item = (
            record.get("query_type"),
            record.get("sql"),
            params,
            record.get("preview_path"),
            record.get("frame_path"),
            image,
        )
        if "box" in record:
            return (*item, self._restore_json(record["box"]))
        return item

    @abstractmethod
    def _process_queue_item(self, item: Any) -> None:
        """Обработать элемент из очереди (реализуется в подклассах)."""
        pass

    @abstractmethod
    def _insert_impl(self, data: Any) -> None:
        pass

    @abstractmethod
    def _update_impl(self, data: Any) -> None:
        pass

class PreparedDatabaseAdapter(DatabaseAdapterBase):
    """Build the same SQL tuple for live writes, offline writes and v1 replay."""

    image_fields: dict[str, str] = {}

    def _prepare_deferred(self, operation, event):
        if operation == "insert":
            return self._prepare_insert(event)
        if operation == "update":
            return self._prepare_update(event)
        raise ValueError("unknown spool operation")

    def _deferred_spool_record(self, operation, event):
        return self._queue_item_spool_record(self._prepare_deferred(operation, event))

    def _after_accept(self, operation, event):
        field = self.image_fields.get(operation)
        if field:
            setattr(event, field, None)

    def _submit(self, operation, event):
        item = self._prepare_deferred(operation, event)
        if item is None:
            return
        try:
            self.queue_in.put(item, block=False)
        except Full as exc:
            error = RuntimeError(f"Database queue is full (maxsize={self.queue_maxsize})")
            self._record_failure(f"enqueue {operation}", error, category="enqueue")
            raise error from exc
        self._after_accept(operation, event)

    def _insert_impl(self, data):
        self._submit("insert", data)

    def _update_impl(self, data):
        self._submit("update", data)

    @abstractmethod
    def _prepare_insert(self, event):
        pass

    @abstractmethod
    def _prepare_update(self, event):
        pass
