from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .database import DATABASE_PATH, PROJECT_ROOT

AUTOMATIC_BACKUP_DIRECTORY = PROJECT_ROOT / "backups" / "automatic"
AUTOMATIC_BACKUP_RETENTION = 7
BACKUP_FILENAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.sqlite3$")
IST = ZoneInfo("Asia/Kolkata")


class DatabaseBackupError(RuntimeError):
    pass


def verify_backup_integrity(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            return connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    except sqlite3.Error:
        return False


def backup_database_if_due(
    database_path: Path = DATABASE_PATH,
    backup_directory: Path = AUTOMATIC_BACKUP_DIRECTORY,
    *,
    now: datetime | None = None,
) -> Path | None:
    if not database_path.is_file():
        raise DatabaseBackupError(f"Database does not exist: {database_path}")
    backup_time = now or datetime.now(IST)
    if backup_time.tzinfo is None:
        raise ValueError("now must be timezone-aware.")

    backup_directory.mkdir(parents=True, exist_ok=True)
    backup_date = backup_time.astimezone(IST).date().isoformat()
    destination_path = backup_directory / f"{backup_date}.sqlite3"
    if destination_path.exists() and verify_backup_integrity(destination_path):
        _prune_automatic_backups(backup_directory)
        return None

    backup_database_to_path(database_path, destination_path, overwrite=True)
    _prune_automatic_backups(backup_directory)
    return destination_path


def backup_database_to_path(
    database_path: Path,
    destination_path: Path,
    *,
    overwrite: bool = False,
) -> Path:
    if not database_path.is_file():
        raise DatabaseBackupError(f"Database does not exist: {database_path}")
    if database_path.resolve() == destination_path.resolve():
        raise DatabaseBackupError("Backup destination must differ from the database.")
    if destination_path.exists() and not overwrite:
        raise FileExistsError(f"Refusing to overwrite backup: {destination_path}")

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{destination_path.stem}.",
            suffix=".tmp",
            dir=destination_path.parent,
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)

        with closing(sqlite3.connect(database_path)) as source:
            with closing(sqlite3.connect(temporary_path)) as destination:
                source.backup(destination)
                destination.commit()
                integrity_rows = destination.execute(
                    "PRAGMA integrity_check"
                ).fetchall()
                if integrity_rows != [("ok",)]:
                    raise DatabaseBackupError(
                        f"SQLite integrity check failed for {destination_path}."
                    )

        os.replace(temporary_path, destination_path)
        temporary_path = None
        if not verify_backup_integrity(destination_path):
            raise DatabaseBackupError(
                f"SQLite integrity check failed for {destination_path}."
            )
        return destination_path
    except DatabaseBackupError:
        raise
    except (OSError, sqlite3.Error) as error:
        raise DatabaseBackupError(
            f"Could not create database backup at {destination_path}: {error}"
        ) from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _prune_automatic_backups(backup_directory: Path) -> None:
    backups = sorted(
        (
            path
            for path in backup_directory.iterdir()
            if path.is_file() and BACKUP_FILENAME.fullmatch(path.name)
        ),
        key=lambda path: path.name,
        reverse=True,
    )
    for old_backup in backups[AUTOMATIC_BACKUP_RETENTION:]:
        old_backup.unlink()
