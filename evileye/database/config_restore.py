"""Shared history decoding and revision-checked local file replacement."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any

from ..core.filelock import with_file_lock


class ConfigRevisionConflict(ValueError):
    """The preview is no longer the current version of this configuration."""


def decode_configuration(value: Any) -> dict:
    """psycopg may return a JSON object or a legacy JSON string."""
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("Конфигурация должна быть объектом JSON")
    return value


def validate_restore(config: dict) -> None:
    """Accept nested pipelines and legacy top-level stage lists."""
    if not isinstance(config, dict) or not config:
        raise ValueError("Пустая конфигурация")
    pipeline = config.get("pipeline", config)
    if not isinstance(pipeline, dict) or not pipeline:
        raise ValueError("Некорректная секция pipeline")
    for key in ("sources", "detectors", "trackers", "preprocessors", "mc_trackers"):
        if key in pipeline:
            items = pipeline[key]
            if isinstance(items, dict):
                items = list(items.values())
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ValueError(f"Некорректная секция {key}")


def _read_file(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Для восстановления нужен обычный файл")
    return path.read_bytes()


def _revision(content: bytes | None) -> str:
    return "missing" if content is None else hashlib.sha256(content).hexdigest()


def read_snapshot(path: Path) -> tuple[dict, str]:
    data = _read_file(path)
    config = {} if data is None else decode_configuration(data.decode("utf-8-sig"))
    return config, _revision(data)


def file_revision(path: Path) -> str:
    """Revision only, with no JSON parsing or configuration data returned."""
    return _revision(_read_file(path))


def _write_copy(path: Path, content: bytes, kind: str) -> Path:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.{kind}.")
    copy = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if copy.read_bytes() != content:
            raise OSError("Запись файла конфигурации не подтверждена")
        return copy
    except BaseException:
        copy.unlink(missing_ok=True)
        raise


def save_configuration(
    path: Path, config: dict, *, create_backup: bool, expected_revision: str | None,
) -> dict:
    """Serialize competing restores and reject changes since the preview."""
    validate_restore(config)
    content = json.dumps(config, indent=4, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if not path.parent.is_dir():
        raise FileNotFoundError(path.parent)
    if path.suffix.lower() != ".json":
        raise ValueError("Для восстановления выберите файл с расширением .json")
    if Path(str(path) + ".lock").is_symlink():
        raise ValueError("Некорректный файл блокировки")
    with with_file_lock(path):
        previous = _read_file(path)
        if expected_revision is not None and _revision(previous) != expected_revision:
            raise ConfigRevisionConflict("Файл изменился после предпросмотра. Откройте его заново.")
        backup = None
        temp = _write_copy(path, content, "tmp")
        try:
            if previous is not None:
                # Preserve the deployment's access bits, but keep backups private.
                if os.name == "posix":
                    temp.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
                if create_backup:
                    backup = _write_copy(path, previous, "backup")
            if _read_file(path) != previous:
                raise ConfigRevisionConflict("Файл изменился во время восстановления")
            os.replace(temp, path)
            if _read_file(path) != content:
                raise OSError("Содержимое записанного файла не совпадает с выбранной версией")
        finally:
            temp.unlink(missing_ok=True)
    return {
        "target_path": str(path), "backup_path": str(backup) if backup else None,
        "revision": _revision(content),
    }
