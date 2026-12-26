"""PostgreSQL adapter for generic plugin alarm events."""

from __future__ import annotations

from psycopg2 import sql
from psycopg2.extras import Json

from .db_adapter import PreparedDatabaseAdapter
from ..utils import threading_events
from .constants import EventType


class DatabaseAdapterAlarmEvents(PreparedDatabaseAdapter):
    def set_params_impl(self):
        super().set_params_impl()
        self.event_name = "AlarmEvent"

    def _insert_impl(self, event):
        if not self.run_flag or not self.query_thread.is_alive():
            error = RuntimeError("Alarm database adapter worker is not running")
            self._record_failure('enqueue alarm', error, category='enqueue')
            raise error
        super()._insert_impl(event)

    def _prepare_insert(self, event):
        fields = [
            "event_id", "alarm_id", "time_stamp", "alarm_type", "severity",
            "source_id", "source_name", "details", "project_id", "job_id",
        ]
        values = [
            event.event_id,
            event.alarm_id,
            event.timestamp,
            event.alarm_type,
            event.severity,
            event.source_id,
            event.source_name,
            Json(event.details),
            self.db_controller.get_project_id(),
            self.db_controller.get_job_id(),
        ]
        query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT (alarm_id) DO NOTHING").format(
            sql.Identifier(self.table_name),
            sql.SQL(", ").join(map(sql.Identifier, fields)),
            sql.SQL(", ").join(sql.Placeholder() * len(fields)),
        )
        return query, values

    def _prepare_update(self, event):
        return None

    def _process_queue_item(self, item):
        query, values = item
        self._checked_write(query, values)
        threading_events.notify(EventType.NEW_EVENT)

