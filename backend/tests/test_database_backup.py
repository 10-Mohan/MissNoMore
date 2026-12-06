import logging
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_ROOT / "backend"
SCRIPTS_DIR = BACKEND_DIR / "scripts"
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(SCRIPTS_DIR))

from app.database_backup import (
    AUTOMATIC_BACKUP_RETENTION,
    DatabaseBackupError,
    backup_database_if_due,
    backup_database_to_path,
    verify_backup_integrity,
)
from collect_delays import DueCycleResult, run_due_with_backup

IST = ZoneInfo("Asia/Kolkata")


class DatabaseBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.database_path = self.root / "fog_mode.db"
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("CREATE TABLE sample (value TEXT)")
            connection.execute("INSERT INTO sample VALUES ('before')")
            connection.commit()
        self.backup_directory = self.root / "backups" / "automatic"

    def test_backup_uses_sqlite_backup_api_and_runs_integrity_check(self) -> None:
        now = datetime.fromisoformat("2026-12-05T19:00:00+05:30")
        backup_path = backup_database_if_due(
            self.database_path,
            self.backup_directory,
            now=now,
        )

        self.assertEqual(backup_path, self.backup_directory / "2026-12-05.sqlite3")
        self.assertTrue(verify_backup_integrity(backup_path))
        with closing(sqlite3.connect(backup_path)) as connection:
            self.assertEqual(
                connection.execute("SELECT value FROM sample").fetchone()[0],
                "before",
            )

        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("INSERT INTO sample VALUES ('after')")
            connection.commit()
        self.assertIsNone(
            backup_database_if_due(
                self.database_path,
                self.backup_directory,
                now=now + timedelta(hours=2),
            )
        )
        with closing(sqlite3.connect(backup_path)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sample").fetchone()[0],
                1,
            )

    def test_retains_seven_automatic_backups_without_deleting_manual_backups(self) -> None:
        manual_backup = self.root / "backups" / "manual-copy.sqlite3"
        manual_backup.parent.mkdir(parents=True)
        manual_backup.write_bytes(b"manual backup")
        start = datetime.fromisoformat("2026-12-01T12:00:00+05:30")

        for day in range(8):
            backup_database_if_due(
                self.database_path,
                self.backup_directory,
                now=start + timedelta(days=day),
            )

        automatic_backups = sorted(path.name for path in self.backup_directory.iterdir())
        self.assertEqual(len(automatic_backups), AUTOMATIC_BACKUP_RETENTION)
        self.assertEqual(automatic_backups[0], "2026-12-02.sqlite3")
        self.assertEqual(automatic_backups[-1], "2026-12-08.sqlite3")
        self.assertEqual(manual_backup.read_bytes(), b"manual backup")

    def test_missing_database_fails_explicitly(self) -> None:
        with self.assertRaisesRegex(DatabaseBackupError, "does not exist"):
            backup_database_if_due(
                self.root / "missing.db",
                self.backup_directory,
                now=datetime.fromisoformat("2026-12-05T19:00:00+05:30"),
            )

    def test_explicit_schema_backup_is_verified_and_never_overwritten(self) -> None:
        destination = self.root / "backups" / "schema" / "before.sqlite3"
        result = backup_database_to_path(self.database_path, destination)

        self.assertEqual(result, destination)
        self.assertTrue(verify_backup_integrity(destination))
        with self.assertRaises(FileExistsError):
            backup_database_to_path(self.database_path, destination)


class DueBackupIntegrationTests(unittest.TestCase):
    def test_backup_failure_does_not_stop_due_collection_or_weather(self) -> None:
        logger = Mock(spec=logging.Logger)
        client = Mock()
        with (
            patch(
                "collect_delays.backup_database_if_due",
                side_effect=DatabaseBackupError("disk unavailable"),
            ),
            patch(
                "collect_delays.run_due",
                return_value=DueCycleResult(0),
            ) as run_due,
            patch("collect_delays.collect_weather_after_train") as collect_weather,
        ):
            result = run_due_with_backup(client, ["12417"], logger)

        self.assertEqual(result, 0)
        run_due.assert_called_once_with(client, ["12417"], logger, dry_run=False)
        collect_weather.assert_called_once_with(logger)
        logger.error.assert_called_once()

    def test_dry_run_does_not_back_up_or_collect_weather(self) -> None:
        logger = Mock(spec=logging.Logger)
        client = Mock()
        with (
            patch("collect_delays.backup_database_if_due") as backup,
            patch(
                "collect_delays.run_due",
                return_value=DueCycleResult(0),
            ) as run_due,
            patch("collect_delays.collect_weather_after_train") as collect_weather,
        ):
            result = run_due_with_backup(
                client,
                ["12417"],
                logger,
                dry_run=True,
            )

        self.assertEqual(result, 0)
        backup.assert_not_called()
        run_due.assert_called_once_with(client, ["12417"], logger, dry_run=True)
        collect_weather.assert_not_called()

    def test_stopped_network_cycle_skips_weather_collection(self) -> None:
        logger = Mock(spec=logging.Logger)
        with (
            patch("collect_delays.backup_database_if_due", return_value=None),
            patch(
                "collect_delays.run_due",
                return_value=DueCycleResult(1, "network"),
            ),
            patch("collect_delays.collect_weather_after_train") as collect_weather,
        ):
            result = run_due_with_backup(Mock(), ["12417"], logger)

        self.assertEqual(result, 1)
        collect_weather.assert_not_called()


if __name__ == "__main__":
    unittest.main()
