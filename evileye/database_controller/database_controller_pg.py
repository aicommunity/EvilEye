import datetime
from threading import Lock, local
import json
import cv2
from ..utils import utils
from ..database.config_restore import decode_configuration
import psycopg2
from ..utils import utils
from .database_controller_base import DatabaseControllerBase
from psycopg2 import sql
from psycopg2 import pool
from psycopg2.pool import PoolError
from psycopg2.extras import Json
import copy
from ..utils import threading_events
from ..core.logger import get_module_logger

from .constants import QueryType, EventType
from .database_error_handler import DatabaseErrorHandler
from .image_storage_service import ImageStorageService
from .database_validator import DatabaseValidator


# Fixed predicates. Not taken from configuration, so sql.SQL is safe here.
RETENTION_PREDICATES = {
    "objects": "COALESCE(time_lost, time_stamp)",
    "zone_events": "time_entered",
    "attribute_events": "COALESCE(time_finished, time_stamp)",
    "camera_events": "time_stamp",
    "schedule_alarm_events": "COALESCE(time_lost, time_stamp)",
    "system_events": "time_stamp",
    "alarm_events": "time_stamp",
}


def _new_connection_pool(*, idle_limit=4, **kwargs):
    # psycopg2 eagerly opens minconn sessions at construction and subsequently
    # uses minconn as the idle pool limit. Grow only when concurrent work arrives.
    connections = pool.ThreadedConnectionPool(1, 10, **kwargs)
    connections.minconn = idle_limit
    return connections


class DatabaseControllerPg(DatabaseControllerBase):
    journal_only = False

    def __init__(self, system_params, controller_type='Writer'):
        self.logger = get_module_logger("database_controller_pg")
        super().__init__(controller_type)
        self.journal_only = controller_type == "Journal"
        self.configuration_info = system_params
        self.cameras_params = system_params.get('pipeline', {}).get('sources', dict())
        self.conn_pool = None
        self._write_context = local()
        self._receipt_lock = Lock()
        self._acknowledged = []
        self.user_name = ""
        self.password = ""
        self.database_name = ""
        self.host_name = ""
        self.port = 0
        self.connect_timeout_secs = 5
        self.statement_timeout_ms = 30000
        self.admin_user_name = ""
        self.admin_password = ""
        self.create_new_project = False
        self.image_dir = "EvilEyeData"
        self.tables = None
        self.preview_height = 0
        self.preview_width = 0
        self.preview_size = (0, 0)
        # Экземплярные переменные вместо статических
        self._project_created = False
        self._job_created = False
        self._project_id = 0
        self._job_id = 0
        # Обработчик ошибок и валидатор
        self.error_handler = DatabaseErrorHandler(logger=self.logger)
        self.validator = DatabaseValidator(logger=self.logger)
        # Сервис сохранения изображений
        self._image_storage: ImageStorageService | None = None

    def set_params_impl(self):
        self.user_name = self.params['user_name']
        self.password = self.params['password']
        self.database_name = self.params['database_name']
        self.host_name = self.params['host_name']
        self.port = self.params['port']
        self.connect_timeout_secs = int(self.params.get('connect_timeout_secs', 5))
        self.statement_timeout_ms = int(self.params.get('statement_timeout_ms', 30000))
        if self.connect_timeout_secs < 1:
            raise ValueError('connect_timeout_secs must be a positive integer')
        if self.statement_timeout_ms < 1:
            raise ValueError('statement_timeout_ms must be a positive integer')
        self.admin_user_name = self.params.get('admin_user_name', 'postgres')
        self.admin_password = self.params.get('admin_password', '')
        self.image_dir = self.params.get('image_dir', self.image_dir)
        if self.journal_only:
            # Standard site credentials contain connection fields only.
            self.create_new_project = False
            self.tables = {}
            return
        self.create_new_project = self.params['create_new_project']
        self.tables = copy.deepcopy(self.params['tables'])
        self.preview_width = self.params.get('preview_width', 150)
        self.preview_height = self.params.get('preview_height', 100)
        self.preview_size = (self.preview_width, self.preview_height)
        # Инициализируем сервис сохранения изображений
        self._image_storage = ImageStorageService(
            image_dir=self.image_dir,
            preview_width=self.preview_width,
            preview_height=self.preview_height,
            logger=self.logger,
        )

    def get_params_impl(self):
        params = dict()
        params['user_name'] = self.user_name
        params['password'] = self.password
        params['database_name'] = self.database_name
        params['host_name'] = self.host_name
        params['port'] = self.port
        params['connect_timeout_secs'] = self.connect_timeout_secs
        params['statement_timeout_ms'] = self.statement_timeout_ms
        params['admin_user_name'] = self.admin_user_name
        params['admin_password'] = self.admin_password
        params['image_dir'] = self.image_dir
        params['create_new_project'] = self.create_new_project
        params['tables'] = copy.deepcopy(self.tables)
        params['preview_width'] = self.preview_width
        params['preview_height'] = self.preview_height
        return params

    def get_cameras_params(self):
        return self.cameras_params

    def get_params(self):
        return self.params

    def default(self):
        self.params['user_name'] = "evil_eye_user"
        self.params['password'] = ""
        self.params['database_name'] = "evil_eye_db"
        self.params['host_name'] = "localhost"
        self.params['port'] = 5432
        self.params['connect_timeout_secs'] = self.connect_timeout_secs
        self.params['statement_timeout_ms'] = self.statement_timeout_ms
        self.params['admin_user_name'] = "postgres"
        self.params['admin_password'] = ""
        self.params['image_dir'] = utils.get_project_root()
        self.set_params_impl()

    def init_impl(self):
        if self.journal_only:
            return True
        self._create_db(self.params['database_name'])
        self.start()
        return True

    def reset_impl(self):
        pass

    def connect_impl(self):
        """
        Подключение к БД.
        ВАЖНО: Любые ошибки подключения логируются, но не пробрасываются дальше,
        чтобы не приводить к падению приложения. Признак неуспешного подключения —
        self.conn_pool is None.
        """
        import platform
        import sys

        try:
            # Логируем контекст подключения для диагностики
            host_display = self.host_name if self.host_name else "localhost"
            password_display = "***" if self.password else "(empty)"
            platform_info = f"{platform.system()} {platform.release()}"

            self.logger.info(
                "Attempting to connect to PostgreSQL database: "
                f"host={host_display}, port={self.port}, "
                f"database={self.database_name}, user={self.user_name}, "
                f"password={password_display}, platform={platform_info}"
            )

            self.conn_pool = _new_connection_pool(
                idle_limit=1 if self.journal_only else 4,
                user=self.user_name,
                password=self.password,
                host=self.host_name,
                port=self.port,
                database=self.database_name,
                connect_timeout=self.connect_timeout_secs,
                options=(f"-c statement_timeout={self.statement_timeout_ms}ms"
                         + (" -c default_transaction_read_only=on" if self.journal_only else "")),
                keepalives=1,
                keepalives_idle=10,
                keepalives_interval=5,
                keepalives_count=3,
            )

            self.logger.info("Database connection pool created successfully")
            if self.journal_only:
                return  # No migrations, receipt tables, projects or jobs for Web reads.

        except psycopg2.OperationalError as ex:
            # Детальное логирование ошибок подключения, но без проброса исключения
            error_details = {
                "error_type": "OperationalError",
                "error_message": str(ex),
                "host": self.host_name,
                "port": self.port,
                "database": self.database_name,
                "user": self.user_name,
                "platform": f"{platform.system()} {platform.release()}",
                "python_version": sys.version,
            }
            self.logger.error(
                f"Database connection failed (OperationalError): {ex}"
            )
            self.logger.debug(f"Connection details: {error_details}")
            self.conn_pool = None
            # НЕ raise — позволяем вызывающему коду обработать ситуацию через is_connected()

        except psycopg2.Error as ex:
            # Обработка других ошибок psycopg2 без проброса исключения
            self.logger.error(
                f"Database connection failed (psycopg2.Error): {ex}"
            )
            self.logger.debug(
                "Connection parameters: "
                f"host={self.host_name}, port={self.port}, "
                f"database={self.database_name}, user={self.user_name}"
            )
            self.conn_pool = None

        except Exception as ex:
            # Обработка любых других исключений без проброса
            self.logger.error(
                f"Unexpected error during database connection: {ex}",
                exc_info=True,
            )
            self.logger.debug(
                "Connection parameters: "
                f"host={self.host_name}, port={self.port}, "
                f"database={self.database_name}, user={self.user_name}"
            )
            self.conn_pool = None

        # Если подключение успешно, продолжаем инициализацию таблиц/проектов
        if self.conn_pool is None:
            # Подключения нет — просто выходим, журнал/БД будут отключены снаружи
            return

        try:
            from .migrations import RENAME_LEGACY_FOV, WRITE_RECEIPTS_DDL

            try:
                self.query_checked(WRITE_RECEIPTS_DDL)
            except psycopg2.Error:
                self.logger.warning("Cannot initialize PostgreSQL write receipts", exc_info=True)
            if "schedule_alarm_events" in self.tables and "fov_events" not in self.tables:
                # Preserve the old data before creating a new empty target.
                self.query_checked(RENAME_LEGACY_FOV)
            present = self.query_checked(
                "SELECT name FROM unnest(%s::text[]) AS names(name) "
                "WHERE to_regclass(quote_ident(name)) IS NOT NULL", (list(self.tables),)
            )
            existing = {row[0] for row in present}
            for table_name in self.tables:
                if table_name not in existing:
                    self.create_table(table_name)

            project_id = 0
            if not self._project_created:
                project_id = self._create_new_project()
                self._project_created = True
                self._project_id = project_id

            if not self._job_created:
                job_id = self._create_new_job(project_id)
                self._job_created = True
                self._job_id = job_id

            self._insert_cam_info(self.cameras_params)

        except Exception as ex:
            # Если ошибка при инициализации таблиц, логируем, но не рушим подключение
            self.logger.warning(
                f"Error during database initialization (tables/projects): {ex}"
            )
            self.logger.debug(
                "Database connection established but initialization incomplete",
                exc_info=True,
            )

    def disconnect_impl(self):
        self.stop()
        if self.conn_pool:
            if getattr(self, "_acknowledged", None):
                self.flush_write_receipts()
            self.conn_pool.closeall()
            self.conn_pool = None

    def is_connected(self):
        """Проверяет, подключена ли база данных."""
        return self.conn_pool is not None

    def query_impl(self, query_string, data=None):
        """Legacy tolerant entry: returns None on failure (NOT the same as empty).

        Prefer ``query_checked`` (raises) in new code. Failure is logged at
        error level so a swallowed query cannot pass unnoticed (TD-AUD-D7).
        """
        try:
            return self.query_checked(query_string, data)
        except Exception as error:
            self.logger.error(
                f'Transaction ({query_string}) failed: {error}',
                exc_info=True,
            )
            return None

    def write_once(self, operation_id, query_string, data):
        """Pass a stable retry key to one transaction on this worker thread."""
        self._write_context.operation_id = operation_id
        try:
            return self.query_once(query_string, data)
        except PoolError as exc:
            # A busy pool is a transient failure. The worker retries with the
            # same operation id and spools if no session becomes available.
            raise psycopg2.OperationalError("PostgreSQL connection pool unavailable") from exc
        finally:
            self._write_context.operation_id = None

    def acknowledge_write(self, operation_id):
        # Only forget a receipt once its file was unlinked. Never expire receipts
        # by age: an offline spool can come back after an arbitrarily long time.
        with self._receipt_lock:
            self._acknowledged.append(operation_id)
            if len(self._acknowledged) < 128:
                return
        self.flush_write_receipts()

    def flush_write_receipts(self):
        with self._receipt_lock:
            batch, self._acknowledged = self._acknowledged, []
        if not batch:
            return
        try:
            self.query_once("DELETE FROM evileye_write_receipts WHERE operation_id = ANY(%s::uuid[])",
                            (batch,))
        except Exception:
            self.logger.warning("Could not remove %d acknowledged PostgreSQL receipts",
                                len(batch), exc_info=True)

    @staticmethod
    def _receipt_sql(cursor, command, values):
        try:
            cursor.execute(command, values)
        except psycopg2.ProgrammingError as exc:
            # The migration may be awaiting a DBA grant. Roll back the whole
            # operation and keep it in the spool until permissions are fixed.
            raise psycopg2.OperationalError("Write receipts unavailable") from exc

    @staticmethod
    def _execute_checked(cursor, query_string, data, operation_id):
        if operation_id:
            DatabaseControllerPg._receipt_sql(
                cursor, "INSERT INTO evileye_write_receipts(operation_id) VALUES (%s) "
                "ON CONFLICT (operation_id) DO NOTHING RETURNING operation_id", (operation_id,)
            )
            if cursor.fetchone() is None:
                DatabaseControllerPg._receipt_sql(
                    cursor, "SELECT result FROM evileye_write_receipts WHERE operation_id = %s",
                    (operation_id,),
                )
                return cursor.fetchone()[0]
        cursor.execute(query_string, data)
        try:
            result = cursor.fetchall()
        except psycopg2.ProgrammingError:
            result = None
        if operation_id and result is not None:
            # Objects and zones need RETURNING data even when COMMIT succeeded
            # but its response was lost before images could be saved.
            DatabaseControllerPg._receipt_sql(
                cursor, "UPDATE evileye_write_receipts SET result = %s WHERE operation_id = %s",
                (Json(result), operation_id),
            )
        return result

    def query_once(self, query_string, data=None):
        """Execute one checked SQL attempt; the caller owns any retry policy."""
        pool = self.conn_pool
        if pool is None:
            raise psycopg2.OperationalError("PostgreSQL connection pool is unavailable")

        connection = pool.getconn()
        cursor = None
        try:
            cursor = connection.cursor()
            operation_id = getattr(getattr(self, "_write_context", None), "operation_id", None)
            result = DatabaseControllerPg._execute_checked(cursor, query_string, data, operation_id)
            connection.commit()
        except Exception:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
                cursor = None

            discard_connection = bool(connection.closed)
            if not discard_connection:
                try:
                    connection.rollback()
                except Exception:
                    discard_connection = True
            try:
                pool.putconn(connection, close=discard_connection)
            except Exception:
                self.logger.exception(
                    "Failed to return a PostgreSQL connection after query failure"
                )
            raise

        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                try:
                    pool.putconn(connection, close=True)
                except Exception:
                    self.logger.exception(
                        "Failed to discard a PostgreSQL connection with a bad cursor"
                    )
                raise
        try:
            pool.putconn(connection)
        except Exception:
            try:
                connection.close()
            except Exception:
                pass
            raise
        return result

    def query_checked(self, query_string, data=None):
        """Execute a query and raise after bounded retries if PostgreSQL fails."""
        result, error = self.error_handler.execute_with_retry(
            func=lambda: self.query_once(query_string, data),
            max_retries=3,
            initial_delay=0.1,
            max_delay=2.0,
            retryable_errors=(psycopg2.OperationalError,),
        )
        if error is not None:
            raise error
        return result

    def _insert_impl(self):
        import queue
        while self.run_flag:
            try:
                query_type, query_string, fields, data, preview_path, frame_path, image = self.queue_in.get(timeout=0.1)
            except queue.Empty:
                continue
            except ValueError:
                break

            if query_string is None:
                continue

            if self.conn_pool is None:
                continue

            _, error = self.error_handler.execute_with_retry(
                lambda: self._execute_object_write(
                    query_type, query_string, data, preview_path, frame_path, image
                ),
                max_retries=3,
                initial_delay=0.1,
                max_delay=0.5,
                retryable_errors=(psycopg2.OperationalError,),
            )
            if error is not None:
                # Audit D3: this record was dropped silently at info level.
                self.logger.error(
                    'Object write failed after retries and was lost: %s', error
                )

    def _execute_object_write(
        self, query_type, query_string, data, preview_path, frame_path, image
    ):
        connection = None
        try:
            connection = self.conn_pool.getconn()
            with connection:
                with connection.cursor() as curs:
                    curs.execute(query_string, data)
                    record = curs.fetchone()
                    row_num = record[0]
                    box = record[1]
                    if self._image_storage:
                        self._image_storage.save_image(preview_path, frame_path, image, box)
            if query_type == QueryType.Insert:
                threading_events.notify(EventType.HANDLER_NEW_OBJECT, row_num)
            elif query_type == QueryType.Update:
                threading_events.notify(EventType.HANDLER_UPDATE_OBJECT, row_num)
        finally:
            if connection:
                self.conn_pool.putconn(connection)

    def _save_image(self, preview_path, frame_path, image, box=None, zone_coords=None):
        if self._image_storage:
            return self._image_storage.save_image(preview_path, frame_path, image, box, zone_coords=zone_coords)
        raise RuntimeError("image storage not initialized")

    def get_fields_names(self, table_name):
        if self.conn_pool is None:
            return None
        return self.tables[table_name].keys()

    def _create_db(self, db_name):
        conn = None
        try:
            # Connect to postgres database using admin credentials to create new database
            conn = psycopg2.connect(
                dbname="postgres",
                user=self.admin_user_name,
                password=self.admin_password,
                host=self.host_name,
                port=self.port,
                connect_timeout=self.connect_timeout_secs,
                options=f"-c statement_timeout={self.statement_timeout_ms}ms",
                keepalives=1,
                keepalives_idle=10,
                keepalives_interval=5,
                keepalives_count=3,
            )
            conn.autocommit = True
            with conn.cursor() as curs:
                curs.execute(sql.SQL('SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s;'), (db_name,))
                db_exists = curs.fetchone()
                if not db_exists:
                    curs.execute(sql.SQL('CREATE DATABASE {database_name};').format(
                        database_name=sql.Identifier(db_name)))
                else:
                    self.logger.info(f'Database {db_name} already exists')
        except psycopg2.OperationalError as exc:
            self.logger.info(exc)
        finally:
            if conn:
                conn.close()

    def create_table(self, table_name):
        if self.conn_pool is None:
            return
        # self.query(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(table_name)))

        fields = []
        for key, value in self.tables[table_name].items():
            if key in ['PRIMARY KEY', 'FOREIGN KEY']:
                # pr_key_fields = value.strip('()').split(',')
                # fields.append(sql.SQL("PRIMARY KEY ({fields})").format(
                #     fields=sql.SQL(",").join(map(sql.Identifier, pr_key_fields))))
                fields.append(sql.SQL("{} {}").format(sql.SQL(key), sql.SQL(value)))
            else:
                fields.append(sql.SQL("{} {}").format(sql.Identifier(key), sql.SQL(value)))

        create_table = sql.SQL("CREATE TABLE IF NOT EXISTS {table}({fields})").format(
            table=sql.Identifier(table_name),
            fields=sql.SQL(',').join(fields))
        self.query(create_table)

    def insert(self, table_name, fields, data, preview_path, frame_path, image):
        if self.conn_pool is None:
            return
        is_valid, error_msg = self.validator.validate_insert_params(table_name, fields, data)
        if not is_valid:
            self.logger.error(f"Invalid INSERT parameters: {error_msg}")
            return
        query_type = QueryType.Insert
        insert_query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING record_id, bounding_box").format(
            sql.Identifier(table_name),
            sql.SQL(",").join(map(sql.Identifier, fields)),
            sql.SQL(', ').join(sql.Placeholder() * len(fields))
        )
        self.queue_in.put((query_type, insert_query, fields, data, preview_path, frame_path, image))
        # self.logger.info(f'Put. Empty: {self.queue_insert.get()}')

    def get_obj_info(self, table_name, obj_id):
        if self.conn_pool is None:
            return None

        query = sql.SQL("SELECT * from {} WHERE object_id = %s").format(sql.Identifier(table_name))
        return self.query(query, (obj_id,))

    def delete_obj(self, table_name, obj_id):
        if self.conn_pool is None:
            return

        del_query = sql.SQL("DELETE from {} WHERE object_id = %s").format(sql.Identifier(table_name))
        self.query(del_query, (obj_id,))

    def release_impl(self):
        pass

    def update(self, table_name, fields, data, obj_id, preview_path, frame_path, image):
        if self.conn_pool is None:
            return

        is_valid, error_msg = self.validator.validate_update_params(table_name, fields, data, obj_id)
        if not is_valid:
            self.logger.error(f"Invalid UPDATE parameters: {error_msg}")
            return

        query_type = QueryType.Update
        data = list(data)
        data.append(obj_id)
        data = tuple(data)
        last_obj_query = sql.SQL('''SELECT distinct on (object_id) record_id FROM {table} WHERE object_id = {id} 
                                    ORDER BY object_id, record_id DESC''').format(
            id=sql.Placeholder(),
            fields=sql.SQL(",").join(map(sql.Identifier, fields)),
            table=sql.Identifier(table_name))
        update_query = sql.SQL('UPDATE {table} SET {data} WHERE record_id=({selected}) '
                               'RETURNING record_id, lost_bounding_box').format(
            table=sql.Identifier(table_name),
            data=sql.SQL(', ').join(
                sql.Composed([sql.Identifier(field), sql.SQL(" = "), sql.Placeholder()]) for field in fields),
            selected=sql.Composed(last_obj_query),
            fields=sql.SQL(",").join(map(sql.Identifier, fields)))
        self.queue_in.put((query_type, update_query, fields, data, preview_path, frame_path, image))

    # def append_info(self, table_name, fields, data):
    #     last_obj_query = sql.SQL('''SELECT distinct on (object_id) count FROM {table} WHERE object_id = {id}
    #                                         ORDER BY object_id, count DESC''').format(
    #         id=sql.Placeholder(),
    #         fields=sql.SQL(",").join(map(sql.Identifier, fields)),
    #         table=sql.Identifier(table_name))

    def has_default(self, table_name, field):
        if self.conn_pool is None:
            return False

        table = self.tables[table_name]
        if 'DEFAULT' not in table[field]:
            return False
        return True

    def _create_new_project(self):
        if not self.create_new_project:
            query = sql.SQL('SELECT max(project_id) from projects')
            project_id = self.query(query)[0][0]
            if project_id is not None:
                return project_id
        cur_time = datetime.datetime.now()
        query = sql.SQL('INSERT INTO projects (creation_time) VALUES (%s) RETURNING project_id')
        project_id = self.query(query, (cur_time,))[0][0]
        return project_id

    def finish_job(self, terminated: bool = False) -> bool:
        """TD-AUD-JOBS: write jobs.finish_time/is_terminated when a job ends.

        Without this every job stayed open forever and the completed/error job
        counters in project statistics were always zero.
        """
        if self.conn_pool is None or not self._job_created or not self._job_id:
            return False
        import datetime

        update = sql.SQL(
            'UPDATE jobs SET finish_time = %s, is_terminated = %s,'
            ' last_record = GREATEST(COALESCE((SELECT max(record_id) FROM objects), first_record - 1), first_record - 1)'
            ' WHERE job_id = %s'
        )
        try:
            rows = self.query_checked(update, (datetime.datetime.now(), bool(terminated), self._job_id))
            self.logger.info("Job %s finished (terminated=%s)", self._job_id, bool(terminated))
            return True
        except Exception as exc:
            self.logger.error("Failed to finish job %s: %s", self._job_id, exc)
            return False

    def _create_new_job(self, project_id):
        cur_time = datetime.datetime.now()
        select_query = sql.SQL('SELECT max(record_id) FROM objects')
        last_row = self.query(select_query)[0][0] if self.query(select_query)[0][0] else 0
        first_record = last_row + 1
        config = json.dumps(self.configuration_info)
        exists, last_job_id, config_id = self._check_if_config_exist(config)
        if exists:
            config = None
        query = sql.SQL('INSERT INTO jobs (creation_time, project_id, first_record, is_terminated,'
                        ' configuration_info, configuration_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING job_id')
        job_id = self.query(query, (cur_time, project_id, first_record, False, config, config_id))[0][0]
        return job_id

    def _insert_cam_info(self, params):
        values = []
        cur_time = datetime.datetime.now()
        for source_params in params:
            full_address = source_params['camera']
            short_address = full_address
            if source_params['source'] == 'VideoFile':
                if '/' in full_address:
                    short_address = full_address.split('/')[-1]
                else:
                    short_address = full_address.split('\\')[-1]
            source_ids = source_params['source_ids']
            roi = source_params['src_coords']
            values.append((full_address, short_address, source_ids, roi, cur_time))
        query = sql.SQL('INSERT INTO camera_information (full_address, short_address, sources, roi, creation_time) '
                        ' VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING')
        for value in values:
            self.query(query, value)

    def update_video_dur(self, source_video_dur):
        sources = source_video_dur.keys()
        for source in sources:
            self.logger.info(source)
            if self.cameras_params[source]['source'] != 'VideoFile':
                continue
            full_address = self.cameras_params[source]['camera']
            query = sql.SQL('UPDATE camera_information SET video_dur_ms = %s WHERE full_address = %s')
            self.query(query, (source_video_dur[source], full_address))

    def save_job_configuration_info(self, config_info):
        job_id = self.get_job_id()
        config = json.dumps(config_info)
        exists, last_job_id, config_id = self._check_if_config_exist(config)
        if exists and last_job_id != job_id:
            config = None
        # Получаем номер последней записи в данном запуске
        update_query = sql.SQL('UPDATE jobs SET configuration_info = %s, configuration_id = %s WHERE job_id = %s;')
        data = (config, config_id, job_id)
        self.query(update_query, data)

    def _check_if_config_exist(self, config) -> tuple[bool, int | None, int]:
        binary_config = config
        query = sql.SQL('SELECT job_id, configuration_id FROM jobs WHERE configuration_info::jsonb = %s::jsonb'
                        ' AND configuration_id IS NOT NULL')
        data = (binary_config,)
        records = self.query(query, data)
        job_id = None
        if not records:
            select_query = sql.SQL('SELECT max(configuration_id) FROM jobs;')
            record = self.query(select_query)
            if not record:
                return False, None, 0
            config_id = record[0][0] + 1 if record[0][0] else 1
            return False, job_id, config_id
        job_id, config_id = records[0]
        return True, job_id, config_id

    def get_project_id(self):
        return self._project_id

    def get_job_id(self):
        return self._job_id

    def purge_old_records(self, days: int) -> dict[str, int]:
        """Delete rows older than ``days`` days from append-only event tables.

        Audit 2026-11 (D4): nothing ever deleted old rows, so the tables grew
        unbounded. Deletes run per table; a missing table does not abort the
        purge. Returns the per-table deleted-row counts.
        """
        days = int(days)
        if days <= 0 or self.conn_pool is None:
            return {}
        known = set(self.tables or {})
        deleted: dict[str, int] = {}
        for table, predicate in RETENTION_PREDICATES.items():
            if known and table not in known and table != "alarm_events":
                continue
            query = sql.SQL("DELETE FROM {table} WHERE {predicate} < NOW() - %s::interval").format(
                table=sql.Identifier(table),
                predicate=sql.SQL(predicate),
            )
            connection = None
            try:
                connection = self.conn_pool.getconn()
                with connection:
                    with connection.cursor() as curs:
                        curs.execute(query, (f"{days} days",))
                        deleted[table] = int(curs.rowcount or 0)
            except Exception as exc:
                undefined = type(exc).__name__ == "UndefinedTable" or getattr(exc, "pgcode", None) == "42P01"
                if undefined:
                    self.logger.info("purge_old_records: %s is absent: %s", table, exc)
                else:
                    self.logger.error("purge_old_records: %s failed: %s", table, exc)
            finally:
                if connection is not None:
                    try:
                        self.conn_pool.putconn(connection)
                    except Exception:
                        pass
        if deleted:
            self.logger.info("purge_old_records (%d days): %s", days, deleted)
        return deleted

    def get_next_event_id(self, table_names: list[str]):
        """
        Get the next event_id across multiple event tables.

        This keeps DB-specific SQL inside the DB layer (used by EventsProcessor).
        Queries each table separately: one missing/broken table no longer kills
        the whole UNION and silently resets ids to 0 (audit 2026-11, D1).
        Returns ``None`` when no table could be queried, so the caller keeps
        its counter instead of restarting from 0 (PK conflicts).
        """
        if self.conn_pool is None:
            return None
        table_names = [t for t in (table_names or []) if t]
        if not table_names:
            return None

        # TD-AUD-D1: a sequence is race-free across concurrent instances;
        # the per-table MAX fallback below covers pre-migration databases.
        try:
            record = self.query("SELECT nextval('event_id_seq')", None)
            if record and record[0] and record[0][0] is not None:
                return int(record[0][0])
        except Exception as exc:
            self.logger.debug("event_id_seq unavailable (%s); using MAX+1", exc)

        max_id = 0
        queried = 0
        for table in table_names:
            query = sql.SQL("SELECT MAX(event_id) FROM {table}").format(
                table=sql.Identifier(table)
            )
            try:
                record = self.query(query, None)
            except Exception as exc:
                self.logger.warning(
                    "get_next_event_id: failed to query %s: %s", table, exc
                )
                continue
            if record is None:
                # query() returns None only on error; a successful query on an
                # empty table yields [[None]].
                continue
            queried += 1
            if record and record[0] and record[0][0] is not None:
                try:
                    max_id = max(max_id, int(record[0][0]))
                except (TypeError, ValueError):
                    continue
        if queried == 0:
            self.logger.error(
                "get_next_event_id: could not query any of %s", table_names
            )
            return None
        return max_id + 1

    def get_config_by_job_id(self, job_id: int) -> dict:
        """
        Получить конфигурацию по ID задания.
        
        Args:
            job_id: ID задания
            
        Returns:
            Словарь с информацией о конфигурации
        """
        try:
            query = sql.SQL("""
                SELECT j.job_id, j.project_id, j.configuration_id, j.creation_time,
                       j.finish_time, j.is_terminated, j.configuration_info
                FROM jobs j
                WHERE j.job_id = %s AND j.configuration_info IS NOT NULL
            """)

            records = self.query(query, (job_id,))

            if not records:
                self.logger.warning(f"No configuration found for job_id: {job_id}")
                return {}

            record = records[0]
            job_id, proj_id, config_id, creation_time, finish_time, is_terminated, config_info = record

            # Определяем статус
            status = "Running"
            if is_terminated:
                if finish_time:
                    status = "Completed"
                else:
                    status = "Terminated"
            elif finish_time:
                status = "Completed"

            result = {
                'job_id': job_id,
                'project_id': proj_id,
                'configuration_id': config_id,
                'creation_time': creation_time,
                'finish_time': finish_time,
                'status': status,
                'configuration_info': decode_configuration(config_info) if config_info is not None else None
            }

            self.logger.info(f"Retrieved configuration for job_id: {job_id}")
            return result

        except Exception as e:
            self.logger.error(f"Error retrieving config for job_id {job_id}: {e}")
            return {}

    def get_unique_configurations(self, limit: int = 50) -> list:
        """
        Получить список уникальных конфигураций.
        
        Args:
            limit: Максимальное количество уникальных конфигураций
            
        Returns:
            Список уникальных конфигураций с метаданными
        """
        try:
            query = sql.SQL("""
                SELECT DISTINCT ON (j.configuration_id) 
                    j.configuration_id,
                    j.job_id,
                    j.project_id,
                    j.creation_time,
                    j.finish_time,
                    j.is_terminated,
                    j.configuration_info,
                    COUNT(*) OVER (PARTITION BY j.configuration_id) as usage_count
                FROM jobs j
                WHERE j.configuration_info IS NOT NULL
                ORDER BY j.configuration_id, j.creation_time DESC
                LIMIT %s
            """)

            records = self.query(query, (limit,))

            result = []
            for record in records:
                config_id, job_id, proj_id, creation_time, finish_time, is_terminated, config_info, usage_count = record

                # Определяем статус
                status = "Running"
                if is_terminated:
                    if finish_time:
                        status = "Completed"
                    else:
                        status = "Terminated"
                elif finish_time:
                    status = "Completed"

                result.append({
                    'configuration_id': config_id,
                    'job_id': job_id,
                    'project_id': proj_id,
                    'creation_time': creation_time,
                    'finish_time': finish_time,
                    'status': status,
                    'usage_count': usage_count,
                    'configuration_info': decode_configuration(config_info) if config_info is not None else None
                })

            self.logger.info(f"Retrieved {len(result)} unique configurations")
            return result

        except Exception as e:
            self.logger.error(f"Error retrieving unique configurations: {e}")
            return []

    def get_config_history(self, start_date=None, end_date=None, project_id=None, limit=100) -> list:
        """
        Получить историю конфигураций с фильтрацией.
        
        Args:
            start_date: Начальная дата для фильтрации
            end_date: Конечная дата для фильтрации
            project_id: ID проекта для фильтрации
            limit: Максимальное количество записей
            
        Returns:
            Список словарей с информацией о конфигурациях
        """
        try:
            query_parts = [
                "SELECT j.job_id, j.project_id, j.configuration_id, j.creation_time,",
                "j.finish_time, j.is_terminated, j.configuration_info",
                "FROM jobs j",
                "WHERE j.configuration_info IS NOT NULL"
            ]

            params = []

            if start_date:
                query_parts.append("AND j.creation_time >= %s")
                params.append(start_date)

            if end_date:
                query_parts.append("AND j.creation_time <= %s")
                params.append(end_date)

            if project_id is not None:
                query_parts.append("AND j.project_id = %s")
                params.append(project_id)

            query_parts.append("ORDER BY j.creation_time DESC")
            query_parts.append("LIMIT %s")
            params.append(limit)

            query = sql.SQL(" ".join(query_parts))

            records = self.query(query, params)

            result = []
            for record in records:
                job_id, proj_id, config_id, creation_time, finish_time, is_terminated, config_info = record

                # Определяем статус
                status = "Running"
                if is_terminated:
                    if finish_time:
                        status = "Completed"
                    else:
                        status = "Terminated"
                elif finish_time:
                    status = "Completed"

                result.append({
                    'job_id': job_id,
                    'project_id': proj_id,
                    'configuration_id': config_id,
                    'creation_time': creation_time,
                    'finish_time': finish_time,
                    'status': status,
                    'configuration_info': decode_configuration(config_info) if config_info is not None else None
                })

            self.logger.info(f"Retrieved {len(result)} configuration history records")
            return result

        except Exception as e:
            self.logger.error(f"Error retrieving config history: {e}")
            return []


if __name__ == '__main__':
    import json

    params_file = open('D:/Git/EvilEye/samples/video_file.json')
    parameters = json.load(params_file)
    db = DatabaseControllerPg(parameters)
    db.set_params(**parameters['database'])
    db.init()
    db.connect()
    # Uncomment, insert your path
    # load_folder = pathlib.Path(r'D:\Git\EvilEye\images\frames')
    # save_folder = pathlib.Path(r'D:\Git\EvilEye\images\frames\with_boxes')
    # utils.utils.draw_boxes_from_db(db, 'emerged', load_folder, save_folder)
    db.disconnect()

    # def query_impl(self):
    #     while self.run_flag:
    #         if self.conn_pool is None:
    #             break
    #
    #         try:
    #             if not self.queue_in.empty():
    #                 query_string, data = self.queue_in.get()
    #             else:
    #                 query_string, data = None, None
    #         except ValueError:
    #             break
    #
    #         connection = None
    #         try:
    #             connection = self.conn_pool.getconn()
    #             with connection:
    #                 with connection.cursor() as curs:
    #                     if query_string is not None:
    #                         self.logger.info(query_string.as_string(curs))
    #                         curs.execute(query_string, data)
    #                         try:
    #                             result = curs.fetchall()
    #                         except psycopg2.ProgrammingError:
    #                             result = None
    #                     else:
    #                         result = None
    #             self.queue_out.put(result)
    #         except psycopg2.OperationalError:
    #             self.logger.info(f'Transaction ({query_string}) is not committed')
    #         finally:
    #             if connection:
    #                 self.conn_pool.putconn(connection)
