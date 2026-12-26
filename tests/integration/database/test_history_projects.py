"""Use disposable temporary tables in an explicitly selected test database."""

import os

import pytest

from evileye.database.config_history_manager import ConfigHistoryManager


@pytest.fixture
def history_db():
    dsn = os.getenv("EVILEYE_TEST_HISTORY_DSN")
    if not dsn:
        pytest.skip("Set EVILEYE_TEST_HISTORY_DSN to an isolated PostgreSQL test database")
    pool = pytest.importorskip("psycopg2.pool").ThreadedConnectionPool(1, 1, dsn)

    class Controller:
        conn_pool = pool

        def is_connected(self):
            return True

        def query(self, query, params=None):
            connection = pool.getconn()
            try:
                with connection, connection.cursor() as cur:
                    cur.execute(query, params)
                    return cur.fetchall() if cur.description else []
            finally:
                pool.putconn(connection)

    db = Controller()
    try:
        db.query("""
            SET search_path = pg_temp, pg_catalog;
            CREATE TEMP TABLE projects (project_id SERIAL PRIMARY KEY, creation_time timestamp);
            CREATE TEMP TABLE jobs (
                job_id SERIAL PRIMARY KEY, project_id integer REFERENCES projects ON DELETE CASCADE,
                configuration_id integer, configuration_info json, is_terminated boolean DEFAULT false,
                creation_time timestamp DEFAULT CURRENT_TIMESTAMP, finish_time timestamp);
            CREATE TEMP TABLE links (
                project_ref integer REFERENCES projects ON DELETE CASCADE);
            INSERT INTO projects (creation_time) VALUES (CURRENT_TIMESTAMP);
        """)
        yield db
    finally:
        pool.closeall()


def test_projects_persist_and_protect_every_fk(history_db):
    manager = ConfigHistoryManager(history_db)
    assert manager.get_projects_list()[0]["project_name"] == "Project 1"
    created = manager.create_project("Новый проект", "Описание")
    assert created["success"] and created["project_id"] == 2
    manager = ConfigHistoryManager(history_db)
    assert manager.get_project_info(2)["project_description"] == "Описание"
    assert manager.update_project(2, "О'Брайен", "Обновление")["success"]
    assert manager.get_projects_list()[1]["project_name"] == "О'Брайен"
    assert not manager.update_project(55, "Нет проекта")["success"]
    assert not manager.create_project("   ")["success"]
    history_db.query("""
        INSERT INTO jobs(project_id, configuration_id, configuration_info)
        VALUES (1, 9, '{"pipeline":{"sources":[]}}'), (1, 10, '"{\\"pipeline\\":{\\"sources\\":[]}}"');
        INSERT INTO links VALUES (2);
    """)
    assert manager.compare_configurations(1, 2)["identical"]
    assert len(manager.get_config_history(project_id=1)) == 2
    assert len(manager.get_unique_configurations()) == 2
    assert not manager.delete_project(1)["success"]
    assert not manager.delete_project(2)["success"]
    assert history_db.query("SELECT project_id FROM jobs") == [(1,), (1,)]
    assert history_db.query("SELECT project_ref FROM links") == [(2,)]
    third = manager.create_project("Пустой")
    assert manager.delete_project(third["project_id"])["success"]
    assert manager.get_project_info(third["project_id"]) is None
    assert not manager.delete_project(third["project_id"])["success"]


def test_rejected_write_rolls_back_migration_and_releases_connection(history_db):
    manager = ConfigHistoryManager(history_db)
    history_db.query("ALTER TABLE projects ADD CONSTRAINT existing_only CHECK (project_id = 1)")
    assert not manager.create_project("Отклонён")["success"]
    assert history_db.query("""
        SELECT attname FROM pg_attribute WHERE attrelid = 'projects'::regclass
        AND attname IN ('project_name', 'project_description')
    """) == []
    assert len(manager.get_projects_list()) == 1
    assert manager.update_project(1, "Существующий")["success"]
