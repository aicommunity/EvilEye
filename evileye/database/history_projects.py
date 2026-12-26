"""Project mutations for the history UI. Existing deployments may lack names."""

from contextlib import contextmanager


@contextmanager
def project_transaction(controller):
    """One checkout, one transaction. Never replay a possibly committed write."""
    pool = controller.conn_pool
    connection = pool.getconn()
    try:
        with connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '2s'")
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            yield cursor
    finally:
        pool.putconn(connection, close=bool(connection.closed))


def save_project(cursor, project_id, name: str, description: str) -> dict:
    if not isinstance(name, str) or not name.strip() or not isinstance(description, str):
        raise ValueError("Укажите название и текстовое описание проекта")
    name = name.strip()
    cursor.execute("""
        SELECT COUNT(*) FROM pg_attribute
        WHERE attrelid = 'projects'::regclass AND NOT attisdropped
          AND attname IN ('project_name', 'project_description')
    """)
    if cursor.fetchone()[0] != 2:
        # No DDL on read, or after the first successful metadata write.
        cursor.execute("""
            ALTER TABLE projects ADD COLUMN IF NOT EXISTS project_name text,
                                 ADD COLUMN IF NOT EXISTS project_description text
        """)
    if project_id is None:
        cursor.execute("""
            INSERT INTO projects (creation_time, project_name, project_description)
            VALUES (CURRENT_TIMESTAMP, %s, %s)
            RETURNING project_id, project_name, project_description
        """, (name, description))
    else:
        cursor.execute("""
            UPDATE projects SET project_name = %s, project_description = %s
            WHERE project_id = %s
            RETURNING project_id, project_name, project_description
        """, (name, description, project_id))
    row = cursor.fetchone()
    if not row:
        raise ValueError("Проект не найден или изменение отклонено")
    return {"project_id": row[0], "project_name": row[1], "project_description": row[2]}


def delete_empty_project(cursor, project_id: int) -> dict:
    """Reject all dependencies, including custom FKs and non-job event tables."""
    from psycopg2 import sql

    # A concurrent FK insert must wait for this transaction's decision.
    cursor.execute("SELECT project_id FROM projects WHERE project_id = %s FOR UPDATE", (project_id,))
    if cursor.fetchone() is None:
        raise ValueError("Проект не найден")
    # A row hidden by RLS must not be deleted by an invisible FK cascade.
    cursor.execute("SET LOCAL row_security = off")
    cursor.execute("""
        SELECT ns.nspname, rel.relname, a.attname, cardinality(c.conkey), ref.attname
        FROM pg_constraint c
        JOIN pg_class rel ON rel.oid = c.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        JOIN pg_attribute a ON a.attrelid = rel.oid AND a.attnum = c.conkey[1]
        JOIN pg_attribute ref ON ref.attrelid = c.confrelid AND ref.attnum = c.confkey[1]
        WHERE c.contype = 'f' AND c.confrelid = 'projects'::regclass
        ORDER BY rel.relname = 'jobs' DESC
    """)
    dependencies = cursor.fetchall()
    if not any(row[1:3] == ("jobs", "project_id") for row in dependencies):
        raise ValueError("Не удалось подтвердить связь с историей заданий")
    for schema, table, column, arity, parent_column in dependencies:
        if arity != 1 or parent_column != "project_id":
            raise ValueError("Проект защищён дополнительной связью")
        query = sql.SQL("SELECT 1 FROM {}.{} WHERE {} = %s LIMIT 1").format(
            sql.Identifier(schema), sql.Identifier(table), sql.Identifier(column)
        )
        cursor.execute(query, (project_id,))
        if cursor.fetchone() is not None:
            raise ValueError("У проекта есть связанные записи. Удалять можно только пустые проекты.")
    cursor.execute("DELETE FROM projects WHERE project_id = %s RETURNING project_id", (project_id,))
    deleted = cursor.fetchone()
    if not deleted:
        raise ValueError("База данных отклонила удаление проекта")
    return {"project_id": deleted[0], "updated_jobs": 0}
