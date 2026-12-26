"""
Startup migrations for EvilEye PostgreSQL schema.

Goal: keep DDL out of hot paths (adapters / GUI reads).
"""

from __future__ import annotations

from typing import Optional


WRITE_RECEIPTS_DDL = """
DO $receipts$
BEGIN
    -- Even CREATE TABLE IF NOT EXISTS requires schema CREATE privileges.
    -- A DBA may have already provisioned the table for a restricted writer.
    IF to_regclass('evileye_write_receipts') IS NULL THEN
        CREATE TABLE IF NOT EXISTS evileye_write_receipts (
            operation_id uuid PRIMARY KEY,
            result jsonb,
            committed_at timestamptz NOT NULL DEFAULT now()
        );
    END IF;
END;
$receipts$;
"""


RENAME_LEGACY_FOV = """
DO $rename$
BEGIN
    IF to_regclass('fov_events') IS NOT NULL
       AND to_regclass('schedule_alarm_events') IS NULL THEN
        ALTER TABLE fov_events RENAME TO schedule_alarm_events;
    END IF;
END;
$rename$;
"""

_EVENT_COLUMNS = {
    "zone_events": {"video_path_entered": "text", "video_path_left": "text"},
    "schedule_alarm_events": {"video_path": "text", "video_path_lost": "text"},
    "fov_events": {"video_path": "text", "video_path_lost": "text"},
    "attribute_events": {
        "preview_path_found": "text", "frame_path_found": "text",
        "preview_path_finished": "text", "frame_path_finished": "text",
        "video_path_found": "text", "video_path_finished": "text",
        "class_id": "integer", "box_found": "real[]", "box_finished": "real[]",
    },
}


def _upgrade_event_columns(query) -> None:
    """Skip absent optional tables and avoid taking DDL locks on current ones."""
    from psycopg2 import sql

    existing = query(
        "SELECT t.name, a.attname FROM unnest(%s::text[]) AS t(name) "
        "JOIN pg_attribute a ON a.attrelid = to_regclass(t.name) "
        "WHERE a.attnum > 0 AND NOT a.attisdropped", (list(_EVENT_COLUMNS),),
    )
    columns = {}
    for table, field in existing or []:
        columns.setdefault(table, set()).add(field)
    for table, fields in columns.items():
        for field, datatype in _EVENT_COLUMNS[table].items():
            if field not in fields:
                query(sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {}").format(
                    sql.Identifier(table), sql.Identifier(field), sql.SQL(datatype)
                ), None)


def _align_event_id_sequence(db_controller, logger=None, *, event_tables=None) -> None:
    """Advance event_id_seq past MAX(event_id) across the event tables."""
    from psycopg2 import sql

    run = (getattr(db_controller, "query_checked", db_controller.query)
           if event_tables is not None else db_controller.query)
    tables = event_tables if event_tables is not None else [
        name for name in (
            "zone_events", "attribute_events", "camera_events", "cam_events",
            "schedule_alarm_events", "fov_events", "alarm_events", "system_events",
        )
        if name in (getattr(db_controller, "tables", None) or {})
    ]
    max_id = 0
    for table in tables:
        query = sql.SQL("SELECT COALESCE(MAX(event_id), 0) FROM {table}").format(
            table=sql.Identifier(table)
        )
        record = run(query, None)
        if record and record[0] and record[0][0] is not None:
            try:
                max_id = max(max_id, int(record[0][0]))
            except (TypeError, ValueError):
                continue
    if max_id <= 0:
        # A fresh sequence already returns 1. Empty tables must not rewind a
        # sequence previously advanced by another writer or by archived events.
        return
    run(
        "SELECT setval('event_id_seq', target.id, target.called) "
        "FROM event_id_seq AS seq, (VALUES (%s::bigint, %s::boolean)) AS target(id, called) "
        "WHERE target.id > seq.last_value OR (target.id = seq.last_value AND NOT seq.is_called)",
        (max_id, True),
    )


def apply_startup_migrations(db_controller, logger: Optional[object] = None) -> None:
    """
    Apply lightweight, idempotent migrations required by recent features.

    This intentionally does not try to be a full migration framework; it only ensures
    presence of columns that are assumed by runtime code.
    """
    if db_controller is None:
        return
    try:
        if hasattr(db_controller, "is_connected") and not db_controller.is_connected():
            return
    except Exception:
        # If controller doesn't support check properly, try anyway.
        pass

    try:
        query = getattr(db_controller, "query_checked", db_controller.query)
        query(WRITE_RECEIPTS_DDL, None)
        query(RENAME_LEGACY_FOV, None)
        _upgrade_event_columns(query)
        query("""
        DO $events$
        BEGIN
        IF to_regclass('alarm_events') IS NULL THEN
        CREATE TABLE IF NOT EXISTS alarm_events (
          event_id integer,
          alarm_id text PRIMARY KEY,
          time_stamp timestamp NOT NULL,
          alarm_type text NOT NULL,
          severity text NOT NULL,
          source_id integer,
          source_name text,
          details jsonb NOT NULL DEFAULT '{}'::jsonb,
          project_id integer,
          job_id integer
        );
        END IF;
        IF to_regclass('idx_alarm_events_time_stamp') IS NULL THEN
            CREATE INDEX IF NOT EXISTS idx_alarm_events_time_stamp ON alarm_events (time_stamp);
        END IF;
        IF to_regclass('event_id_seq') IS NULL THEN
            CREATE SEQUENCE IF NOT EXISTS event_id_seq START 1;
        END IF;
        END;
        $events$;
        """, None)
        # Alarm tables may not be listed in the configuration, and legacy
        # FOV tables may have been renamed. Look at the actual schema.
        tables = query(
            "SELECT t.name FROM unnest(%s::text[]) AS t(name) "
            "JOIN pg_attribute a ON a.attrelid = to_regclass(t.name) "
            "WHERE a.attname = 'event_id' AND NOT a.attisdropped",
            (["zone_events", "attribute_events", "camera_events", "cam_events",
              "schedule_alarm_events", "fov_events", "alarm_events", "system_events"],),
        )
        _align_event_id_sequence(db_controller, logger, event_tables=[row[0] for row in tables])
        if logger:
            try:
                logger.info("DB startup migrations applied (idempotent)")
            except Exception:
                pass
    except Exception as e:
        if logger:
            try:
                logger.warning(f"DB startup migrations failed: {e}")
            except Exception:
                pass
