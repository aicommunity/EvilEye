"""Сервис управления базой данных и адаптерами."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional

from evileye.core.interfaces import IDatabaseAdapter
from evileye.core.logger import get_module_logger
from evileye.database_controller.database_controller_pg import DatabaseControllerPg
from evileye.database_controller.db_adapter_objects import DatabaseAdapterObjects
from evileye.database_controller.db_adapter_cam_events import DatabaseAdapterCamEvents
from evileye.database_controller.db_adapter_schedule_alarm_events import DatabaseAdapterScheduleAlarmEvents
from evileye.database_controller.db_adapter_fov_events import DatabaseAdapterFieldOfViewEvents
from evileye.database_controller.db_adapter_zone_events import DatabaseAdapterZoneEvents
from evileye.database_controller.db_adapter_system_events import DatabaseAdapterSystemEvents
from evileye.database_controller.db_adapter_attribute_events import DatabaseAdapterAttributeEvents
from evileye.database_controller.migrations import apply_startup_migrations

# Audit 2026-11 (D4): daily purge of append-only tables. Disabled unless
# database.retention_days is set to a positive number of days.
RETENTION_PURGE_INTERVAL_SEC = 24 * 3600


class DatabaseService:
    """Сервис для управления подключением к БД и адаптерами."""

    def __init__(self):
        """Инициализация сервиса."""
        self.logger = get_module_logger("database_service")
        self._db_controller: Optional[DatabaseControllerPg] = None
        self._adapters: Dict[str, IDatabaseAdapter] = {}
        self._retention_days = 0
        self._retention_thread: Optional[threading.Thread] = None
        self._retention_stop = threading.Event()

    def initialize_database(
            self,
            db_config: Dict[str, Any],
            system_params: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Инициализировать подключение к БД.

        Args:
            db_config: Конфигурация БД
            system_params: Системные параметры

        Returns:
            True если подключение успешно, False иначе
        """
        if not db_config:
            self.logger.info("Database configuration is empty, skipping database initialization")
            self._db_controller = None
            return False
        try:
            self._db_controller = DatabaseControllerPg(system_params or {})
            self._db_controller.set_params(**db_config)
            self._db_controller.init()

            # Попытка подключения
            self._db_controller.connect()
            if not self._db_controller.is_connected():
                self.logger.warning("Database connection failed during initialization")
                self._db_controller = None
                return False

            # Apply idempotent schema migrations once at startup.
            # This keeps DDL out of adapters / GUI read paths.
            try:
                apply_startup_migrations(self._db_controller, logger=self.logger)
            except Exception as e:
                self.logger.warning(f"Failed to apply startup migrations: {e}")

            self.logger.info("Database connected successfully")
            self._start_retention_loop(db_config)
            return True
        except Exception as e:
            self.logger.warning(f"Database initialization failed: {e}")
            self._db_controller = None
            return False

    # -- Retention (audit 2026-11, D4) -----------------------------------

    def _start_retention_loop(self, db_config: Dict[str, Any]) -> None:
        try:
            retention_days = int(db_config.get("retention_days", 0) or 0)
        except (TypeError, ValueError):
            retention_days = 0
        self._retention_days = retention_days
        if retention_days <= 0:
            return
        self.logger.info(
            "Database retention enabled: purging rows older than %d days daily",
            retention_days,
        )
        self._retention_stop.clear()
        self._retention_thread = threading.Thread(
            target=self._retention_loop,
            name="DatabaseRetention",
            daemon=True,
        )
        self._retention_thread.start()

    def _retention_loop(self) -> None:
        # First purge shortly after startup, then once a day.
        while not self._retention_stop.wait(30.0):
            controller = self._db_controller
            if controller is None:
                return
            try:
                if controller.is_connected():
                    controller.purge_old_records(self._retention_days)
            except Exception:
                self.logger.exception("Database retention purge failed")
            if self._retention_stop.wait(RETENTION_PURGE_INTERVAL_SEC):
                return

    def _stop_retention_loop(self) -> None:
        self._retention_stop.set()
        thread = self._retention_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._retention_thread = None

    def initialize_adapters(self, adapters_config: Dict[str, Dict[str, Any]]) -> None:
        """Инициализировать адаптеры БД.

        Args:
            adapters_config: Конфигурация адаптеров {имя_класса: параметры}
        """
        if not self._db_controller:
            self.logger.warning("Cannot initialize adapters: database controller not initialized")
            return

        adapter_classes = {
            'DatabaseAdapterObjects': DatabaseAdapterObjects,
            'DatabaseAdapterCamEvents': DatabaseAdapterCamEvents,
            'DatabaseAdapterScheduleAlarmEvents': DatabaseAdapterScheduleAlarmEvents,
            'DatabaseAdapterFieldOfViewEvents': DatabaseAdapterFieldOfViewEvents,
            'DatabaseAdapterZoneEvents': DatabaseAdapterZoneEvents,
            'DatabaseAdapterAttributeEvents': DatabaseAdapterAttributeEvents,
            'DatabaseAdapterSystemEvents': DatabaseAdapterSystemEvents,
        }

        for adapter_name, adapter_class in adapter_classes.items():
            if adapter_name in adapters_config:
                try:
                    adapter = adapter_class(self._db_controller)
                    adapter.set_params(**adapters_config[adapter_name])
                    adapter.init()
                    self._adapters[adapter_name] = adapter
                    if adapter_name == 'DatabaseAdapterFieldOfViewEvents':
                        self._adapters['DatabaseAdapterScheduleAlarmEvents'] = adapter
                    elif adapter_name == 'DatabaseAdapterScheduleAlarmEvents':
                        self._adapters['DatabaseAdapterFieldOfViewEvents'] = adapter
                    self.logger.debug(f"Initialized adapter: {adapter_name}")
                except Exception as e:
                    self.logger.error(f"Failed to initialize adapter {adapter_name}: {e}")

    def get_db_controller(self) -> Optional[DatabaseControllerPg]:
        """Получить контроллер БД.

        Returns:
            Контроллер БД или None
        """
        return self._db_controller

    def get_adapter(self, adapter_name: str) -> Optional[IDatabaseAdapter]:
        """Получить адаптер по имени.

        Args:
            adapter_name: Имя адаптера

        Returns:
            Адаптер или None
        """
        return self._adapters.get(adapter_name)

    def get_all_adapters(self) -> Dict[str, IDatabaseAdapter]:
        """Получить все адаптеры.

        Returns:
            Словарь {имя: адаптер}
        """
        return self._adapters.copy()

    def start_adapters(self) -> None:
        """Запустить все адаптеры."""
        seen: set[int] = set()
        for name, adapter in self._adapters.items():
            adapter_id = id(adapter)
            if adapter_id in seen:
                continue
            seen.add(adapter_id)
            try:
                adapter.start()
                self.logger.debug(f"Started adapter: {name}")
            except Exception as e:
                self.logger.error(f"Failed to start adapter {name}: {e}")

    def stop_adapters(self) -> None:
        """Остановить все адаптеры."""
        seen: set[int] = set()
        for name, adapter in self._adapters.items():
            adapter_id = id(adapter)
            if adapter_id in seen:
                continue
            seen.add(adapter_id)
            try:
                adapter.stop()
                self.logger.debug(f"Stopped adapter: {name}")
            except Exception as e:
                self.logger.error(f"Failed to stop adapter {name}: {e}")

    def wait_for_adapter_workers(self, timeout: float = 30.0) -> bool:
        """Wait until adapter threads leave, so the pool is not closed under them."""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if not self._adapter_worker_alive():
                return True
            time.sleep(0.05)
        alive = self._adapter_worker_alive()
        if alive:
            self.logger.error(
                "Database adapter workers still alive after %.1fs; delaying disconnect failed",
                timeout,
            )
        return not alive

    def _adapter_worker_alive(self) -> bool:
        seen: set[int] = set()
        for adapter in self._adapters.values():
            adapter_id = id(adapter)
            if adapter_id in seen:
                continue
            seen.add(adapter_id)
            thread = getattr(adapter, "query_thread", None)
            if thread is not None and thread.is_alive():
                return True
        return False

    def is_connected(self) -> bool:
        """Проверить подключение к БД.

        Returns:
            True если подключено, False иначе
        """
        return self._db_controller is not None and self._db_controller.is_connected()

    def release(self) -> None:
        """Освободить ресурсы БД и адаптеров."""
        self._stop_retention_loop()
        self.stop_adapters()
        if self._db_controller:
            self._db_controller = None
        self._adapters.clear()
        self.logger.info("Database service released")
