import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.health_report import build_health_report

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime.fromisoformat("2026-12-05T19:00:00+05:30")


class HealthReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.database_path = self.root / "fog_mode.db"
        self.usage_path = self.root / ".railradar_usage.sqlite3"
        self.log_path = self.root / "logs" / "collector.log"
        self.backup_directory = self.root / "backups" / "automatic"
        self.train_list_path = self.root / "trains.json"
        self.catalog_path = self.root / "train_catalog.json"
        self._create_database()
        self._write_catalog()
        self._write_usage()
        self._write_backup(NOW - timedelta(hours=37))
        self.log_path.parent.mkdir(parents=True)
        self.log_path.write_text(
            "2026-12-05 18:00:00,000 ERROR fetch failed\n"
            "2026-12-04 18:00:00,000 ERROR too old\n",
            encoding="utf-8",
        )

    def test_reports_staleness_errors_due_runs_and_all_observed_day_buckets(self) -> None:
        report = build_health_report(
            database_path=self.database_path,
            request_database_path=self.usage_path,
            log_path=self.log_path,
            backup_directory=self.backup_directory,
            train_list_path=self.train_list_path,
            catalog_path=self.catalog_path,
            now=NOW,
        )

        self.assertEqual(report["status"], "WARNING")
        self.assertEqual(report["errors_last_24h"], 1)
        self.assertEqual(report["last_successful_train_fetch"], None)
        self.assertEqual(
            report["observed_days_per_train_station_pair"],
            {"0": 5, "1-4": 1, "5-13": 1, "14+": 1},
        )
        self.assertEqual(report["due_runs_now"], 1)
        self.assertEqual(report["requests_used_today"]["total"], 17)
        self.assertEqual(report["requests_used_today"]["automatic"], 5)
        self.assertEqual(report["latest_backup"]["integrity"], "ok")
        self.assertTrue(any("run(s) are due" in reason for reason in report["reasons"]))
        self.assertTrue(any("weather fetch" in reason for reason in report["reasons"]))
        self.assertTrue(any("backup is older" in reason for reason in report["reasons"]))

    def test_reports_ok_when_recent_fetches_backup_and_due_run_success_exist(self) -> None:
        recent = (NOW - timedelta(minutes=20)).astimezone(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                """INSERT INTO raw_live_responses
                   (train_number, start_date, fetched_at) VALUES (?, ?, ?)""",
                ("T0", "2026-12-05", recent),
            )
            connection.execute(
                """INSERT INTO train_run_states
                   (train_number, start_date, status, last_success_at,
                    last_attempt_at, next_poll_at, attempt_count, reported_delay_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "T0",
                    "2026-12-05",
                    "running",
                    recent,
                    recent,
                    (NOW + timedelta(hours=2)).isoformat(),
                    1,
                    0,
                ),
            )
            connection.execute(
                "UPDATE weather_collection_state SET last_success_at = ? WHERE id = 1",
                (recent,),
            )
            connection.commit()
        self._write_backup(NOW - timedelta(hours=1))
        self.log_path.write_text("", encoding="utf-8")

        report = build_health_report(
            database_path=self.database_path,
            request_database_path=self.usage_path,
            log_path=self.log_path,
            backup_directory=self.backup_directory,
            train_list_path=self.train_list_path,
            catalog_path=self.catalog_path,
            now=NOW,
        )

        self.assertEqual(report["status"], "OK")
        self.assertEqual(report["reasons"], ["No health warnings."])
        self.assertEqual(report["due_runs_now"], 0)
        self.assertIsNotNone(report["last_successful_train_fetch"])
        self.assertIsNotNone(report["last_successful_weather_fetch"])

    def _create_database(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.executescript(
                """
                CREATE TABLE raw_live_responses (
                    train_number TEXT,
                    start_date TEXT,
                    fetched_at TEXT
                );
                CREATE TABLE train_snapshots (
                    train_number TEXT,
                    station_code TEXT,
                    start_date TEXT,
                    actual_arrival TEXT,
                    actual_departure TEXT,
                    provenance TEXT
                );
                CREATE TABLE train_run_states (
                    train_number TEXT,
                    start_date TEXT,
                    status TEXT,
                    last_success_at TEXT,
                    last_attempt_at TEXT,
                    next_poll_at TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    reported_delay_minutes INTEGER
                );
                CREATE TABLE weather_collection_state (
                    id INTEGER PRIMARY KEY,
                    last_success_at TEXT
                );
                INSERT INTO weather_collection_state (id, last_success_at)
                VALUES (1, '2026-12-05T00:00:00+00:00');
                """
            )
            for train_number, station_code, days in (
                ("T1", "C", 1),
                ("T2", "D", 5),
                ("T3", "E", 14),
            ):
                for day in range(days):
                    connection.execute(
                        """INSERT INTO train_snapshots
                           (train_number, station_code, start_date, actual_arrival,
                            provenance)
                           VALUES (?, ?, ?, ?, 'observed')""",
                        (
                            train_number,
                            station_code,
                            f"2026-11-{day + 1:02d}",
                            "2026-11-01T12:00:00+05:30",
                        ),
                    )
            connection.commit()

    def _write_catalog(self) -> None:
        train_numbers = ["T0", "T1", "T2", "T3"]
        catalog = {
            "T0": {
                "sourceCode": "A",
                "runDays": ["sat"],
                "schedule": [
                    {
                        "stationCode": "A",
                        "isHalt": True,
                        "departure": "18:00",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "B",
                        "isHalt": True,
                        "arrival": "23:00",
                        "arrivalDay": 1,
                    },
                ],
            }
        }
        for train_number, station in (("T1", "C"), ("T2", "D"), ("T3", "E")):
            catalog[train_number] = {
                "sourceCode": station,
                "runDays": [],
                "schedule": [
                    {
                        "stationCode": station,
                        "isHalt": True,
                        "departure": "10:00",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": f"{station}2",
                        "isHalt": True,
                        "arrival": "11:00",
                        "arrivalDay": 1,
                    },
                ],
            }
        self.train_list_path.write_text(json.dumps(train_numbers), encoding="utf-8")
        self.catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    def _write_usage(self) -> None:
        with closing(sqlite3.connect(self.usage_path)) as connection:
            connection.execute(
                """CREATE TABLE railradar_daily_counts (
                    day TEXT PRIMARY KEY,
                    request_count INTEGER NOT NULL,
                    automatic_count INTEGER NOT NULL
                )"""
            )
            connection.execute(
                "INSERT INTO railradar_daily_counts VALUES (?, ?, ?)",
                ("2026-12-05", 17, 5),
            )
            connection.commit()

    def _write_backup(self, created_at: datetime) -> None:
        self.backup_directory.mkdir(parents=True, exist_ok=True)
        path = self.backup_directory / "2026-12-04.sqlite3"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS backup_marker (value TEXT)")
            connection.commit()
        timestamp = created_at.astimezone(timezone.utc).timestamp()
        os.utime(path, (timestamp, timestamp))


if __name__ == "__main__":
    unittest.main()
