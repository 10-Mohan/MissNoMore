import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qs, urlparse
from unittest.mock import Mock, patch
from urllib.request import Request

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.collector import collector_instance_lock
from app.weather import (
    HOURLY_VARIABLES,
    WeatherCollectionError,
    WeatherStation,
    collect_weather_after_train,
    collect_weather_locked,
    ensure_weather_schema_locked,
    fetch_open_meteo,
    join_arrival_with_forecast,
    load_halt_stations,
    parse_weather_response,
)

SAMPLE_PATH = PROJECT_ROOT / "samples" / "open_meteo_forecast.json"
SAMPLE_STATIONS = [
    WeatherStation("CNB", 26.31, 80.34),
    WeatherStation("NDLS", 28.64, 77.22),
]
FETCHED_AT = "2026-12-05T12:30:00+00:00"


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class WeatherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.database_path = self.root / "fog_mode.db"
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("CREATE TABLE pre_weather_marker (value TEXT)")
            connection.execute("INSERT INTO pre_weather_marker VALUES ('preserved')")
            connection.commit()
        self.lock_path = self.root / "logs" / "collector.lock"

    def test_saved_response_parses_nulls_and_ist_times(self) -> None:
        body = SAMPLE_PATH.read_bytes()
        rows = parse_weather_response(body, SAMPLE_STATIONS, FETCHED_AT)

        self.assertEqual(len(rows), 6)
        cnb_first = rows[0]
        self.assertEqual(cnb_first["station_code"], "CNB")
        self.assertEqual(
            cnb_first["forecast_target_time"],
            "2026-12-05T18:00:00+05:30",
        )
        self.assertIsNone(cnb_first["model_run_time"])
        self.assertIsNone(rows[1]["visibility"])
        self.assertIsNone(rows[2]["relative_humidity_2m"])
        self.assertEqual(rows[2]["visibility"], 0.0)

    def test_batch_request_uses_documented_hourly_variables_and_timezone(self) -> None:
        with patch(
            "app.weather.urlopen",
            return_value=FakeResponse(b"[]"),
        ) as opener:
            fetch_open_meteo(SAMPLE_STATIONS)

        request = opener.call_args.args[0]
        self.assertIsInstance(request, Request)
        query = parse_qs(urlparse(request.full_url).query)
        self.assertEqual(query["latitude"], ["26.31,28.64"])
        self.assertEqual(query["longitude"], ["80.34,77.22"])
        self.assertEqual(query["hourly"], [",".join(HOURLY_VARIABLES)])
        self.assertEqual(query["forecast_hours"], ["72"])
        self.assertEqual(query["timezone"], ["Asia/Kolkata"])
        self.assertEqual(opener.call_args.kwargs["timeout"], 30)

    def test_schema_backup_precedes_weather_schema_creation(self) -> None:
        with collector_instance_lock(self.lock_path):
            backup_path = ensure_weather_schema_locked(self.database_path)

        self.assertIsNotNone(backup_path)
        self.assertTrue(backup_path.is_file())
        with closing(sqlite3.connect(backup_path)) as backup:
            tables = {
                row[0]
                for row in backup.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertNotIn("weather_forecasts", tables)
        with closing(sqlite3.connect(self.database_path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertIn("weather_forecasts", tables)
        self.assertIn("weather_collection_state", tables)

    def test_load_halt_stations_filters_and_deduplicates_catalog(self) -> None:
        train_list = self.root / "trains.json"
        catalog = self.root / "train_catalog.json"
        stations = self.root / "stations.json"
        train_list.write_text('["1", "2"]', encoding="utf-8")
        catalog.write_text(
            json.dumps(
                {
                    "1": {
                        "schedule": [
                            {"stationCode": "CNB", "isHalt": True},
                            {"stationCode": "PASS", "isHalt": False},
                        ]
                    },
                    "2": {"schedule": [{"stationCode": "CNB", "isHalt": True}]},
                }
            ),
            encoding="utf-8",
        )
        stations.write_text(
            json.dumps(
                [
                    {"code": "CNB", "lat": 26.31, "lng": 80.34},
                    {"code": "PASS", "lat": 27.0, "lng": 81.0},
                ]
            ),
            encoding="utf-8",
        )

        result = load_halt_stations(train_list, catalog, stations)
        self.assertEqual(result, [WeatherStation("CNB", 26.31, 80.34)])

    def test_weather_collection_is_six_hourly_and_keeps_history(self) -> None:
        self._write_station_files()
        body = SAMPLE_PATH.read_bytes()
        calls: list[int] = []

        def fake_fetcher(stations: Sequence[WeatherStation]) -> bytes:
            self.assertEqual(len(stations), 2)
            calls.append(1)
            return body

        first_time = datetime.fromisoformat("2026-12-05T12:30:00+00:00")
        with collector_instance_lock(self.lock_path):
            first = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=first_time,
                fetcher=fake_fetcher,
            )
            skipped = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=first_time + timedelta(hours=2),
                fetcher=fake_fetcher,
            )
            second = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=first_time + timedelta(hours=6),
                fetcher=fake_fetcher,
            )

        self.assertIsNotNone(first)
        self.assertIsNone(skipped)
        self.assertIsNotNone(second)
        self.assertEqual(len(calls), 2)
        self.assertEqual(first.requests_made, 1)
        self.assertEqual(first.rows_stored, 6)
        with closing(sqlite3.connect(self.database_path)) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM weather_forecasts"
            ).fetchone()[0]
        self.assertEqual(count, 12)

    def test_arrival_join_uses_latest_forecast_strictly_before_prediction(self) -> None:
        with collector_instance_lock(self.lock_path):
            ensure_weather_schema_locked(self.database_path)
        arrival_event = {
            "train_number": "12417",
            "station_code": "CNB",
            "event_type": "arrival",
            "scheduled_time": "2026-12-05T18:30:00+05:30",
        }
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.row_factory = sqlite3.Row
            self._insert_forecast(
                connection,
                "2026-12-05T18:00:00+05:30",
                "2026-12-05T11:00:00+00:00",
                17.0,
            )
            self._insert_forecast(
                connection,
                "2026-12-05T18:00:00+05:30",
                "2026-12-05T12:00:00+00:00",
                16.0,
            )
            self._insert_forecast(
                connection,
                "2026-12-05T18:00:00+05:30",
                "2026-12-05T13:00:00+00:00",
                15.0,
            )
            connection.commit()

            joined = join_arrival_with_forecast(
                connection,
                arrival_event,
                datetime.fromisoformat("2026-12-05T12:30:00+00:00"),
            )
            historical = join_arrival_with_forecast(
                connection,
                {
                    **arrival_event,
                    "scheduled_time": "2026-12-01T18:30:00+05:30",
                },
                datetime.fromisoformat("2026-12-05T14:00:00+00:00"),
            )

        self.assertIsNotNone(joined)
        self.assertEqual(
            joined["weather"]["fetched_at"],
            "2026-12-05T12:00:00+00:00",
        )
        self.assertEqual(joined["weather"]["temperature_2m"], 16.0)
        self.assertIsNone(historical)

    def test_non_arrival_events_are_rejected(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection:
            with self.assertRaises(ValueError):
                join_arrival_with_forecast(
                    connection,
                    {"event_type": "departure"},
                    datetime.now(timezone.utc),
                )

    def test_weather_failure_is_logged_without_escaping_into_train_collection(self) -> None:
        logger = Mock()
        with patch(
            "app.weather.collect_weather_locked",
            side_effect=WeatherCollectionError("weather service unavailable"),
        ):
            collect_weather_after_train(logger)

        logger.error.assert_called_once()
        self.assertIn("train collection is unaffected", logger.error.call_args.args[0])

    def test_weather_failures_retry_after_30_minutes_then_back_off(self) -> None:
        self._write_station_files()
        start = datetime.fromisoformat("2026-12-05T12:30:00+00:00")
        calls: list[int] = []

        def fail_then_succeed(_: Sequence[WeatherStation]) -> bytes:
            calls.append(1)
            if len(calls) < 3:
                raise WeatherCollectionError("temporary DNS failure")
            return SAMPLE_PATH.read_bytes()

        with collector_instance_lock(self.lock_path):
            with self.assertRaises(WeatherCollectionError):
                collect_weather_locked(
                    database_path=self.database_path,
                    train_list_path=self.root / "trains.json",
                    catalog_path=self.root / "train_catalog.json",
                    stations_path=self.root / "stations.json",
                    now=start,
                    fetcher=fail_then_succeed,
                )
            skipped = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=start + timedelta(minutes=29),
                fetcher=fail_then_succeed,
            )
            with self.assertRaises(WeatherCollectionError):
                collect_weather_locked(
                    database_path=self.database_path,
                    train_list_path=self.root / "trains.json",
                    catalog_path=self.root / "train_catalog.json",
                    stations_path=self.root / "stations.json",
                    now=start + timedelta(minutes=30),
                    fetcher=fail_then_succeed,
                )
            still_backing_off = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=start + timedelta(minutes=89),
                fetcher=fail_then_succeed,
            )
            success = collect_weather_locked(
                database_path=self.database_path,
                train_list_path=self.root / "trains.json",
                catalog_path=self.root / "train_catalog.json",
                stations_path=self.root / "stations.json",
                now=start + timedelta(minutes=90),
                fetcher=fail_then_succeed,
            )

        self.assertIsNone(skipped)
        self.assertIsNone(still_backing_off)
        self.assertIsNotNone(success)
        self.assertEqual(len(calls), 3)
        with closing(sqlite3.connect(self.database_path)) as connection:
            state = connection.execute(
                """SELECT consecutive_failures, last_error, next_attempt_at
                   FROM weather_collection_state WHERE id = 1"""
            ).fetchone()
        self.assertEqual(state[0], 0)
        self.assertIsNone(state[1])
        self.assertEqual(
            state[2],
            (start + timedelta(minutes=90, hours=6)).isoformat(),
        )

    def _write_station_files(self) -> None:
        (self.root / "trains.json").write_text('["12417", "12004"]', encoding="utf-8")
        (self.root / "train_catalog.json").write_text(
            json.dumps(
                {
                    "12417": {
                        "schedule": [
                            {"stationCode": "CNB", "isHalt": True},
                            {"stationCode": "NDLS", "isHalt": True},
                        ]
                    },
                    "12004": {"schedule": [{"stationCode": "CNB", "isHalt": True}]},
                }
            ),
            encoding="utf-8",
        )
        (self.root / "stations.json").write_text(
            json.dumps(
                [
                    {"code": "CNB", "lat": 26.31, "lng": 80.34},
                    {"code": "NDLS", "lat": 28.64, "lng": 77.22},
                ]
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _insert_forecast(
        connection: sqlite3.Connection,
        target_time: str,
        fetched_at: str,
        temperature: float,
    ) -> None:
        connection.execute(
            """INSERT INTO weather_forecasts
               (station_code, forecast_target_time, fetched_at, temperature_2m)
               VALUES ('CNB', ?, ?, ?)""",
            (target_time, fetched_at, temperature),
        )


if __name__ == "__main__":
    unittest.main()
