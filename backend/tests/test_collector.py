import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.collector import (
    cache_train_details,
    create_tables,
    daily_pacing_limit,
    ensure_stations_cache,
    load_run_states,
    load_train_catalog,
    load_train_numbers,
    parse_live_response,
    plan_due_runs,
    persist_live_response,
    queue_late_catchup,
    record_run_success,
    record_run_attempt,
    record_run_error,
    record_run_network_failure,
)
from app.models import RawLiveResponse, TrainRunState, TrainSnapshot
from app.polling_simulation import simulate_polling
from app.railradar import RailRadarClient
from app.snapshot_rebuild import rebuild_snapshots_from_raw
from app.status_report import classify_scheduled_events
from app.training_data import load_observed_training_events

FIXTURE_TRAIN_NUMBER = "99999"


def cached_live_fixture() -> bytes:
    return json.dumps(
        {
            "data": {
                "trainNumber": FIXTURE_TRAIN_NUMBER,
                "startDate": "2026-12-04",
                "isLive": True,
                "status": "completed",
                "lastUpdatedAt": "2026-12-05T07:20:00+05:30",
                "route": [
                    {
                        "sequence": 1,
                        "stationCode": "AAA",
                        "stationName": "Alpha Station",
                        "isHalt": True,
                        "scheduledDeparture": "2026-12-04T22:10:00+05:30",
                        "actualDeparture": "2026-12-04T22:21:58+05:30",
                        "delayDeparture": 12,
                        "provenance": "observed",
                        "status": "departed",
                    },
                    {
                        "sequence": 2,
                        "stationCode": "PASS",
                        "stationName": "Pass-through",
                        "isHalt": False,
                        "scheduledArrival": "2026-12-04T22:30:00+05:30",
                        "scheduledDeparture": "2026-12-04T22:30:00+05:30",
                    },
                    {
                        "sequence": 3,
                        "stationCode": "BBB",
                        "stationName": "Bravo Junction",
                        "isHalt": True,
                        "scheduledArrival": "2026-12-05T00:25:00+05:30",
                        "scheduledDeparture": "2026-12-05T00:30:00+05:30",
                        "status": "departed",
                    },
                    {
                        "sequence": 4,
                        "stationCode": "CCC",
                        "stationName": "Charlie Central",
                        "isHalt": True,
                        "scheduledArrival": "2026-12-05T07:15:00+05:30",
                        "actualArrival": "2026-12-05T07:10:00+05:30",
                        "delayArrival": -5,
                        "provenance": "observed",
                        "status": "departed",
                    },
                ],
            }
        }
    ).encode("utf-8")


def train_details_fixture() -> bytes:
    route = [
        {
            "sequence": 1,
            "station": {"code": "AAA", "name": "Alpha Station", "lat": 11.1, "lng": 77.1},
            "isHalt": True,
            "arrival": None,
            "arrivalDay": None,
            "departure": "22:10",
            "departureDay": 1,
        },
        {
            "sequence": 2,
            "station": {"code": "PASS", "name": "Pass-through", "lat": 11.2, "lng": 77.2},
            "isHalt": False,
            "arrival": "22:30",
            "arrivalDay": 1,
            "departure": "22:30",
            "departureDay": 1,
        },
        {
            "sequence": 3,
            "station": {"code": "BBB", "name": "Bravo Junction", "lat": 11.3, "lng": 77.3},
            "isHalt": True,
            "arrival": "00:25",
            "arrivalDay": 2,
            "departure": "00:30",
            "departureDay": 2,
        },
        {
            "sequence": 4,
            "station": {"code": "CCC", "name": "Charlie Central", "lat": 11.4, "lng": 77.4},
            "isHalt": True,
            "arrival": "07:15",
            "arrivalDay": 2,
            "departure": None,
            "departureDay": None,
        },
    ]
    return json.dumps(
        {
            "data": {
                "train": {
                    "number": FIXTURE_TRAIN_NUMBER,
                    "name": "Fixture Express",
                    "runDays": ["mon", "fri"],
                    "source": {"code": "AAA"},
                },
                "route": route,
            }
        }
    ).encode("utf-8")


def trains_between_fixture() -> bytes:
    return json.dumps(
        {
            "data": {
                "from": {"code": "AAA"},
                "to": {"code": "BBB"},
                "trains": [{"number": FIXTURE_TRAIN_NUMBER}],
            }
        }
    ).encode("utf-8")


def live_response(
    train_number: str,
    start_date: str,
    stop: dict[str, object],
    *,
    run_status: str = "running",
    last_updated_at: str = "2026-12-05T17:00:00+05:30",
) -> bytes:
    return json.dumps(
        {
            "data": {
                "trainNumber": train_number,
                "startDate": start_date,
                "lastUpdatedAt": last_updated_at,
                "status": run_status,
                "route": [
                    {
                        "sequence": 1,
                        "stationCode": "TEST",
                        "stationName": "Test Station",
                        "isHalt": True,
                        **stop,
                    }
                ],
            }
        }
    ).encode("utf-8")


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        database_path = Path(self.temp_dir.name) / "collector.sqlite3"
        self.engine = create_engine(URL.create("sqlite", database=str(database_path)))
        create_tables(self.engine)
        self.addCleanup(self.engine.dispose)
        self.session = Session(self.engine)
        self.addCleanup(self.session.close)

    def test_live_fixture_stores_only_halts_and_preserves_nulls_and_overnight_times(self) -> None:
        response_body = cached_live_fixture()
        live_data, snapshots = parse_live_response(FIXTURE_TRAIN_NUMBER, response_body)
        self.assertTrue(live_data["isLive"])
        expected_halts = sum(
            stop.get("isHalt") is True
            for stop in live_data["route"]
        )
        self.assertEqual(len(snapshots), expected_halts)

        data = persist_live_response(
            self.session,
            FIXTURE_TRAIN_NUMBER,
            response_body,
            fetched_at="2026-12-05T03:00:00+00:00",
        )
        rows = self.session.scalars(
            select(TrainSnapshot).where(
                TrainSnapshot.train_number == FIXTURE_TRAIN_NUMBER
            )
        ).all()
        self.assertEqual(len(rows), expected_halts)
        by_code = {row.station_code: row for row in rows}

        bbb = by_code["BBB"]
        self.assertEqual(bbb.start_date, "2026-12-04")
        self.assertEqual(bbb.scheduled_arrival, "2026-12-05T00:25:00+05:30")
        self.assertEqual(bbb.scheduled_departure, "2026-12-05T00:30:00+05:30")
        self.assertEqual(bbb.station_status, "departed")
        self.assertEqual(bbb.run_status, "completed")
        self.assertIsNone(bbb.actual_arrival)
        self.assertIsNone(bbb.actual_departure)
        self.assertIsNone(bbb.arrival_delay)
        self.assertIsNone(bbb.departure_delay)
        self.assertIsNone(bbb.provenance)
        self.assertEqual(bbb.fetched_at, "2026-12-05T03:00:00+00:00")
        self.assertEqual(data["status"], "completed")

        origin = by_code["AAA"]
        self.assertIsNone(origin.scheduled_arrival)
        self.assertIsNone(origin.actual_arrival)
        self.assertEqual(origin.actual_departure, "2026-12-04T22:21:58+05:30")
        destination = by_code["CCC"]
        self.assertIsNone(destination.scheduled_departure)
        self.assertIsNone(destination.actual_departure)
        self.assertEqual(destination.run_status, "completed")

    def test_refetch_updates_known_values_but_nulls_do_not_erase_them(self) -> None:
        sample_data = json.loads(cached_live_fixture())
        bbb = next(
            stop
            for stop in sample_data["data"]["route"]
            if stop["stationCode"] == "BBB"
        )
        bbb["actualArrival"] = "2026-12-05T00:42:00+05:30"
        bbb["delayArrival"] = 17
        bbb["provenance"] = "observed"
        persist_live_response(
            self.session,
            FIXTURE_TRAIN_NUMBER,
            json.dumps(sample_data).encode("utf-8"),
            fetched_at="2026-12-05T03:00:00+00:00",
        )

        persist_live_response(
            self.session,
            FIXTURE_TRAIN_NUMBER,
            cached_live_fixture(),
            fetched_at="2026-12-05T03:05:00+00:00",
        )

        bbb_row = self.session.scalar(
            select(TrainSnapshot).where(
                TrainSnapshot.train_number == FIXTURE_TRAIN_NUMBER,
                TrainSnapshot.station_code == "BBB",
            )
        )
        self.assertEqual(bbb_row.actual_arrival, "2026-12-05T00:42:00+05:30")
        self.assertEqual(bbb_row.arrival_delay, 17)
        self.assertEqual(bbb_row.provenance, "observed")
        self.assertEqual(bbb_row.fetched_at, "2026-12-05T03:05:00+00:00")
        self.assertEqual(
            self.session.scalar(select(func.count()).select_from(RawLiveResponse)),
            2,
        )

    def test_upcoming_predictions_are_separate_and_not_training_labels(self) -> None:
        body = live_response(
            "99901",
            "2026-12-05",
            {
                "status": "upcoming",
                "provenance": "predicted",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:05:00+05:30",
                "delayArrival": 5,
            },
        )
        persist_live_response(
            self.session,
            "99901",
            body,
            fetched_at="2026-12-05T12:00:00+00:00",
        )
        row = self.session.scalar(select(TrainSnapshot))
        self.assertIsNone(row.actual_arrival)
        self.assertIsNone(row.arrival_delay)
        self.assertEqual(row.predicted_arrival, "2026-12-05T18:05:00+05:30")
        self.assertEqual(row.predicted_arrival_delay, 5)
        self.assertEqual(
            row.predicted_last_updated_at,
            "2026-12-05T17:00:00+05:30",
        )
        self.assertEqual(row.predicted_fetched_at, "2026-12-05T12:00:00+00:00")
        training = load_observed_training_events(self.session.connection())
        self.assertEqual(training, [])
        status = classify_scheduled_events(
            [
                {
                    "station_code": row.station_code,
                    "scheduled_arrival": row.scheduled_arrival,
                    "actual_arrival": row.actual_arrival,
                    "scheduled_departure": row.scheduled_departure,
                    "actual_departure": row.actual_departure,
                    "provenance": row.provenance,
                    "station_status": row.station_status,
                    "run_status": row.run_status,
                }
            ],
            datetime.fromisoformat("2026-12-05T17:35:00+05:30"),
        )
        self.assertEqual(status["TEST"]["not_yet_due"], 1)

    def test_predicted_departure_at_station_is_not_stored_as_actual(self) -> None:
        body = live_response(
            "99902",
            "2026-12-05",
            {
                "status": "at-station",
                "provenance": "predicted",
                "scheduledDeparture": "2026-12-05T17:00:00+05:30",
                "actualDeparture": "2026-12-05T17:20:00+05:30",
                "delayDeparture": 20,
            },
        )
        persist_live_response(
            self.session,
            "99902",
            body,
            fetched_at="2026-12-05T12:10:00+00:00",
        )
        row = self.session.scalar(select(TrainSnapshot))
        self.assertIsNone(row.actual_departure)
        self.assertIsNone(row.departure_delay)
        self.assertEqual(row.predicted_departure, "2026-12-05T17:20:00+05:30")
        self.assertEqual(row.predicted_departure_delay, 20)
        status = classify_scheduled_events(
            [
                {
                    "station_code": row.station_code,
                    "scheduled_arrival": row.scheduled_arrival,
                    "actual_arrival": row.actual_arrival,
                    "scheduled_departure": row.scheduled_departure,
                    "actual_departure": row.actual_departure,
                    "provenance": row.provenance,
                    "station_status": row.station_status,
                    "run_status": row.run_status,
                }
            ],
            datetime.fromisoformat("2026-12-05T17:35:00+05:30"),
        )
        self.assertEqual(status["TEST"]["pending"], 1)

    def test_delayed_past_schedule_is_pending_until_station_is_reached(self) -> None:
        body = live_response(
            "99903",
            "2026-12-05",
            {
                "status": "upcoming",
                "scheduledArrival": "2026-12-05T16:00:00+05:30",
            },
        )
        persist_live_response(
            self.session,
            "99903",
            body,
            fetched_at="2026-12-05T11:00:00+00:00",
        )
        row = self.session.scalar(select(TrainSnapshot))
        status = classify_scheduled_events(
            [
                {
                    "station_code": row.station_code,
                    "scheduled_arrival": row.scheduled_arrival,
                    "actual_arrival": row.actual_arrival,
                    "scheduled_departure": row.scheduled_departure,
                    "actual_departure": row.actual_departure,
                    "provenance": row.provenance,
                    "station_status": row.station_status,
                    "run_status": row.run_status,
                }
            ],
            datetime.fromisoformat("2026-12-05T17:35:00+05:30"),
        )
        self.assertEqual(status["TEST"]["pending"], 1)
        self.assertEqual(status["TEST"]["missing"], 0)

    def test_prediction_then_observation_preserves_observed_value(self) -> None:
        predicted = live_response(
            "99904",
            "2026-12-05",
            {
                "status": "upcoming",
                "provenance": "predicted",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:10:00+05:30",
                "delayArrival": 10,
            },
        )
        observed = live_response(
            "99904",
            "2026-12-05",
            {
                "status": "at-station",
                "provenance": "observed",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:08:00+05:30",
                "delayArrival": 8,
            },
        )
        newer_prediction = live_response(
            "99904",
            "2026-12-05",
            {
                "status": "upcoming",
                "provenance": "predicted",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:12:00+05:30",
                "delayArrival": 12,
            },
        )
        persist_live_response(
            self.session, "99904", predicted, fetched_at="2026-12-05T12:30:00+00:00"
        )
        persist_live_response(
            self.session, "99904", observed, fetched_at="2026-12-05T12:40:00+00:00"
        )
        persist_live_response(
            self.session,
            "99904",
            newer_prediction,
            fetched_at="2026-12-05T12:45:00+00:00",
        )

        row = self.session.scalar(select(TrainSnapshot))
        self.assertEqual(row.actual_arrival, "2026-12-05T18:08:00+05:30")
        self.assertEqual(row.arrival_delay, 8)
        self.assertEqual(row.predicted_arrival, "2026-12-05T18:12:00+05:30")
        self.assertEqual(row.predicted_arrival_delay, 12)
        self.assertEqual(row.provenance, "observed")
        training = load_observed_training_events(self.session.connection())
        self.assertEqual(len(training), 1)
        self.assertEqual(training[0]["actual_time"], "2026-12-05T18:08:00+05:30")
        self.assertEqual(training[0]["delay_minutes"], 8)
        with self.assertRaises(OperationalError):
            self.session.connection().exec_driver_sql(
                "DELETE FROM observed_training_events"
            )

    def test_actual_time_after_fetch_is_rejected(self) -> None:
        body = live_response(
            "99905",
            "2026-12-05",
            {
                "status": "departed",
                "provenance": "observed",
                "scheduledDeparture": "2026-12-05T17:00:00+05:30",
                "actualDeparture": "2026-12-05T17:10:00+05:30",
                "delayDeparture": 10,
            },
        )
        persist_live_response(
            self.session,
            "99905",
            body,
            fetched_at="2026-12-05T11:30:00+00:00",
        )
        row = self.session.scalar(select(TrainSnapshot))
        self.assertIsNone(row.actual_departure)
        self.assertIsNone(row.departure_delay)

    def test_status_report_separates_observed_missing_pending_and_future_events(self) -> None:
        rows = [
            {
                "station_code": "OBS",
                "scheduled_arrival": "2026-12-05T16:00:00+05:30",
                "actual_arrival": "2026-12-05T16:02:00+05:30",
                "scheduled_departure": None,
                "actual_departure": None,
                "provenance": "observed",
                "station_status": "at-station",
                "run_status": "running",
            },
            {
                "station_code": "MISS",
                "scheduled_arrival": "2026-12-05T16:00:00+05:30",
                "actual_arrival": None,
                "scheduled_departure": None,
                "actual_departure": None,
                "provenance": None,
                "station_status": "departed",
                "run_status": "running",
            },
            {
                "station_code": "PEND",
                "scheduled_arrival": None,
                "actual_arrival": None,
                "scheduled_departure": "2026-12-05T16:00:00+05:30",
                "actual_departure": None,
                "provenance": "predicted",
                "station_status": "at-station",
                "run_status": "running",
            },
            {
                "station_code": "FUT",
                "scheduled_arrival": "2026-12-05T18:00:00+05:30",
                "actual_arrival": None,
                "scheduled_departure": None,
                "actual_departure": None,
                "provenance": "predicted",
                "station_status": "upcoming",
                "run_status": "running",
            },
            {
                "station_code": "COMP",
                "scheduled_arrival": "2026-12-05T16:00:00+05:30",
                "actual_arrival": None,
                "scheduled_departure": None,
                "actual_departure": None,
                "provenance": None,
                "station_status": "upcoming",
                "run_status": "completed",
            },
        ]
        result = classify_scheduled_events(
            rows,
            datetime.fromisoformat("2026-12-05T17:00:00+05:30"),
        )
        self.assertEqual(result["OBS"]["observed"], 1)
        self.assertEqual(result["OBS"]["due_events"], 1)
        self.assertEqual(result["MISS"]["missing"], 1)
        self.assertEqual(result["PEND"]["pending"], 1)
        self.assertEqual(result["FUT"]["not_yet_due"], 1)
        self.assertEqual(result["COMP"]["missing"], 1)
        self.assertNotIn("arrival", result)

    def test_rebuild_from_raw_is_safe_to_run_twice_and_preserves_raw_rows(self) -> None:
        predicted = live_response(
            "99906",
            "2026-12-05",
            {
                "status": "upcoming",
                "provenance": "predicted",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:10:00+05:30",
                "delayArrival": 10,
            },
        )
        observed = live_response(
            "99906",
            "2026-12-05",
            {
                "status": "at-station",
                "provenance": "observed",
                "scheduledArrival": "2026-12-05T18:00:00+05:30",
                "actualArrival": "2026-12-05T18:08:00+05:30",
                "delayArrival": 8,
            },
        )
        persist_live_response(
            self.session, "99906", predicted, fetched_at="2026-12-05T12:30:00+00:00"
        )
        persist_live_response(
            self.session, "99906", observed, fetched_at="2026-12-05T12:40:00+00:00"
        )
        database_path = Path(self.engine.url.database)
        lock_path = Path(self.temp_dir.name) / "collector.lock"
        self.session.close()
        self.engine.dispose()

        first = rebuild_snapshots_from_raw(database_path, lock_path)
        second = rebuild_snapshots_from_raw(database_path, lock_path)

        self.assertEqual(first.raw_response_count, 2)
        self.assertEqual(second.raw_response_count, 2)
        self.assertEqual(first.after, second.after)
        self.assertEqual(first.after["rows"], 1)
        self.assertEqual(first.after["actual_arrivals"], 1)
        self.assertEqual(first.after["predicted_arrivals"], 1)
        self.assertEqual(first.after["invalid_actual_provenance"], 0)
        self.assertTrue(first.backup_path.is_file())
        self.assertTrue(second.backup_path.is_file())

        with closing(sqlite3.connect(database_path)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM raw_live_responses").fetchone()[0],
                2,
            )
            actual_row = connection.execute(
                """SELECT actual_arrival, arrival_delay, predicted_arrival,
                          provenance
                   FROM train_snapshots"""
            ).fetchone()
            self.assertEqual(
                actual_row,
                (
                    "2026-12-05T18:08:00+05:30",
                    8,
                    "2026-12-05T18:10:00+05:30",
                    "observed",
                ),
            )
            self.assertEqual(
                connection.execute(
                    """SELECT COUNT(*) FROM train_snapshots
                       WHERE (actual_arrival IS NOT NULL OR actual_departure IS NOT NULL)
                         AND COALESCE(provenance, '') != 'observed'"""
                ).fetchone()[0],
                0,
            )
        for backup in (first.backup_path, second.backup_path):
            with closing(sqlite3.connect(backup)) as connection:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM raw_live_responses").fetchone()[0],
                    2,
                )

    def test_station_catalog_is_built_from_details_and_reused(self) -> None:
        client = Mock(spec=RailRadarClient)
        client.get_train.return_value = train_details_fixture()
        live_data = json.loads(cached_live_fixture())["data"]
        stations_path = Path(self.temp_dir.name) / "stations.json"

        ensure_stations_cache(client, FIXTURE_TRAIN_NUMBER, live_data, stations_path)
        ensure_stations_cache(client, FIXTURE_TRAIN_NUMBER, live_data, stations_path)

        client.get_train.assert_called_once_with(FIXTURE_TRAIN_NUMBER)
        stations = json.loads(stations_path.read_text(encoding="utf-8"))
        bbb = next(station for station in stations if station["code"] == "BBB")
        self.assertEqual(
            bbb,
            {
                "code": "BBB",
                "name": "Bravo Junction",
                "lat": 11.3,
                "lng": 77.3,
            },
        )

    def test_train_details_cache_persists_schedules_run_days_and_dedupes_stations(self) -> None:
        client = Mock(spec=RailRadarClient)
        client.get_train.return_value = train_details_fixture()
        catalog_path = Path(self.temp_dir.name) / "train_catalog.json"
        stations_path = Path(self.temp_dir.name) / "stations.json"
        stations_path.write_text(
            json.dumps(
                [
                    {"code": "BBB", "name": "Old Name", "lat": 1.0, "lng": 2.0},
                    {"code": "BBB", "name": "Duplicate", "lat": 3.0, "lng": 4.0},
                ]
            ),
            encoding="utf-8",
        )

        self.assertTrue(
            cache_train_details(
                client,
                FIXTURE_TRAIN_NUMBER,
                catalog_path=catalog_path,
                stations_path=stations_path,
            )
        )
        self.assertFalse(
            cache_train_details(
                client,
                FIXTURE_TRAIN_NUMBER,
                catalog_path=catalog_path,
                stations_path=stations_path,
            )
        )

        cached_train = load_train_catalog(catalog_path)[FIXTURE_TRAIN_NUMBER]
        self.assertEqual(cached_train["trainName"], "Fixture Express")
        self.assertEqual(cached_train["runDays"], ["mon", "fri"])
        self.assertEqual(len(cached_train["schedule"]), 4)
        stations = json.loads(stations_path.read_text(encoding="utf-8"))
        codes = [station["code"] for station in stations]
        self.assertEqual(len(codes), len(set(codes)))
        client.get_train.assert_called_once()

    def test_train_details_refreshes_cached_entry_when_name_is_missing(self) -> None:
        client = Mock(spec=RailRadarClient)
        client.get_train.return_value = train_details_fixture()
        catalog_path = Path(self.temp_dir.name) / "train_catalog.json"
        stations_path = Path(self.temp_dir.name) / "stations.json"
        catalog_path.write_text(
            json.dumps(
                {
                    FIXTURE_TRAIN_NUMBER: {
                        "trainNumber": FIXTURE_TRAIN_NUMBER,
                        "runDays": ["mon", "fri"],
                        "sourceCode": "AAA",
                        "schedule": [],
                    }
                }
            ),
            encoding="utf-8",
        )

        self.assertTrue(
            cache_train_details(
                client,
                FIXTURE_TRAIN_NUMBER,
                catalog_path=catalog_path,
                stations_path=stations_path,
            )
        )

        cached_train = load_train_catalog(catalog_path)[FIXTURE_TRAIN_NUMBER]
        self.assertEqual(cached_train["trainName"], "Fixture Express")
        client.get_train.assert_called_once_with(
            FIXTURE_TRAIN_NUMBER,
            use_cache=True,
            automatic=False,
        )

    def test_completed_run_state_persists_and_suppresses_future_polling(self) -> None:
        data = json.loads(cached_live_fixture())["data"]
        fetched_at = datetime.fromisoformat("2026-12-05T13:20:00+05:30")
        record_run_success(self.session, FIXTURE_TRAIN_NUMBER, data, fetched_at)
        states = load_run_states(self.session)

        self.assertEqual(
            states[(FIXTURE_TRAIN_NUMBER, "2026-12-04")]["status"],
            "completed",
        )
        self.assertIsNone(
            states[(FIXTURE_TRAIN_NUMBER, "2026-12-04")]["next_poll_at"]
        )
        catalog = {
            FIXTURE_TRAIN_NUMBER: {
                "runDays": ["fri"],
                "sourceCode": "AAA",
                "schedule": [
                    {
                        "stationCode": "AAA",
                        "departure": "22:10",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "CCC",
                        "arrival": "07:15",
                        "arrivalDay": 2,
                    },
                ],
            }
        }
        self.assertEqual(
            plan_due_runs(catalog, [FIXTURE_TRAIN_NUMBER], states, fetched_at),
            [],
        )

    def test_project_train_list_and_between_sample_fixture(self) -> None:
        self.assertEqual(
            load_train_numbers(),
            [
                "12417", "12418", "12004", "22436", "22416", "12034", "12452",
                "12560", "12562", "12556", "12424", "12302", "12314", "12310",
                "12394", "12420", "12398", "12566", "15566", "20802",
            ],
        )
        between_body = trains_between_fixture()
        between = json.loads(between_body)
        self.assertEqual(between["data"]["from"]["code"], "AAA")
        self.assertEqual(between["data"]["to"]["code"], "BBB")
        self.assertIn("trains", between["data"])
        with self.assertRaises(ValueError):
            parse_live_response(FIXTURE_TRAIN_NUMBER, between_body)

    def test_due_planning_handles_overnight_runs_and_polls_through_six_hour_delay(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["fri"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "22:10",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "07:15",
                        "arrivalDay": 2,
                    },
                ],
            }
        }
        now = datetime.fromisoformat("2026-12-05T13:45:00+05:30")
        run_state = {
            ("12417", "2026-12-04"): {
                "attempt_count": 6,
                "last_attempt_at": "2026-12-05T06:15:00+00:00",
                "reported_delay_minutes": 360,
            }
        }

        due = plan_due_runs(catalog, ["12417"], run_state, now)

        self.assertEqual(len(due), 1)
        self.assertEqual(due[0].start_date, "2026-12-04")
        self.assertEqual(
            due[0].scheduled_arrival.isoformat(),
            "2026-12-05T07:15:00+05:30",
        )
        self.assertTrue(due[0].final_fetch)
        self.assertEqual(due[0].deadline, now)

    def test_due_planning_respects_next_poll_completion_and_max_age(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["fri"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "22:10",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "07:15",
                        "arrivalDay": 2,
                    },
                ],
            }
        }
        now = datetime.fromisoformat("2026-12-05T13:20:00+05:30")
        next_poll = "2026-12-05T08:30:00+00:00"
        self.assertEqual(
            plan_due_runs(
                catalog,
                ["12417"],
                {("12417", "2026-12-04"): {"next_poll_at": next_poll}},
                now,
            ),
            [],
        )
        self.assertEqual(
            plan_due_runs(
                catalog,
                ["12417"],
                {("12417", "2026-12-04"): {"status": "completed"}},
                now,
            ),
            [],
        )

    def test_network_failure_does_not_consume_attempt_and_retries_next_wake(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["mon"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "10:00",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "18:00",
                        "arrivalDay": 1,
                    },
                ],
            }
        }
        now = datetime.fromisoformat("2026-12-07T11:00:00+05:30")
        run = plan_due_runs(catalog, ["12417"], {}, now)[0]
        record_run_attempt(self.session, run, now)
        record_run_network_failure(
            self.session,
            run,
            "RailRadar network request failed: getaddrinfo failed",
            now,
        )

        state = load_run_states(self.session)[("12417", "2026-12-07")]
        self.assertEqual(state["attempt_count"], 0)
        self.assertEqual(state["next_poll_at"], "2026-12-07T05:45:00+00:00")
        self.assertEqual(
            plan_due_runs(catalog, ["12417"], load_run_states(self.session), now + timedelta(minutes=14)),
            [],
        )
        self.assertEqual(
            len(
                plan_due_runs(
                    catalog,
                    ["12417"],
                    load_run_states(self.session),
                    now + timedelta(minutes=15),
                )
            ),
            1,
        )

    def test_queued_late_catchup_is_due_after_the_normal_poll_deadline(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["fri"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "22:10",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "07:15",
                        "arrivalDay": 2,
                    },
                ],
            }
        }
        now = datetime.fromisoformat("2026-12-05T13:20:00+05:30")
        self.session.add(
            TrainRunState(
                train_number="12417",
                start_date="2026-12-04",
                status="running",
                attempt_count=2,
                last_error="getaddrinfo failed",
            )
        )
        self.session.commit()
        queue_late_catchup(self.session, "12417", "2026-12-04", now)

        due = plan_due_runs(
            catalog,
            ["12417"],
            load_run_states(self.session),
            now,
        )
        self.assertEqual(len(due), 1)
        self.assertTrue(due[0].late_catchup)
        self.assertTrue(due[0].final_fetch)

        record_run_success(
            self.session,
            "12417",
            {"startDate": "2026-12-04", "status": "completed"},
            now,
            scheduled_run=due[0],
        )
        self.assertFalse(
            load_run_states(self.session)[("12417", "2026-12-04")][
                "late_catchup_pending"
            ]
        )

        after_max_delay = datetime.fromisoformat("2026-12-05T19:16:00+05:30")
        self.assertEqual(
            plan_due_runs(catalog, ["12417"], {}, after_max_delay),
            [],
        )

    def test_daily_pacing_limit_tracks_elapsed_day(self) -> None:
        now = datetime.fromisoformat("2026-12-05T13:20:00+05:30")

        self.assertEqual(daily_pacing_limit(now), 112)

    def test_run_attempts_and_failures_are_persisted_and_rescheduled(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["mon"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "10:00",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "18:00",
                        "arrivalDay": 1,
                    },
                ],
            }
        }
        now = datetime.fromisoformat("2026-12-07T11:00:00+05:30")
        run = plan_due_runs(catalog, ["12417"], {}, now)[0]
        self.assertEqual(record_run_attempt(self.session, run, now), 1)
        record_run_error(
            self.session,
            "12417",
            "2026-12-07",
            "temporary failure",
            now,
            run,
        )

        state = load_run_states(self.session)[("12417", "2026-12-07")]
        self.assertEqual(state["attempt_count"], 1)
        self.assertEqual(state["last_attempt_at"], "2026-12-07T05:30:00+00:00")
        self.assertEqual(
            state["next_poll_at"],
            "2026-12-07T08:30:00+00:00",
        )

    def test_seven_day_simulation_uses_fake_clock_and_reserves_final_polls(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                "sourceCode": "PRYJ",
                "schedule": [
                    {
                        "stationCode": "PRYJ",
                        "departure": "10:00",
                        "departureDay": 1,
                    },
                    {
                        "stationCode": "NDLS",
                        "arrival": "18:00",
                        "arrivalDay": 1,
                    },
                ],
            }
        }
        start = datetime.fromisoformat("2026-12-07T00:00:00+05:30")
        on_time = simulate_polling(catalog, ["12417"], start, days=7)
        six_hours_late = simulate_polling(
            catalog,
            ["12417"],
            start,
            days=7,
            delay_minutes=360,
        )

        self.assertLessEqual(on_time.peak_requests_per_day, 200)
        self.assertLessEqual(six_hours_late.peak_requests_per_day, 200)
        self.assertEqual(on_time.missed_final_fetches, set())
        self.assertEqual(six_hours_late.missed_final_fetches, set())
        self.assertLessEqual(max(on_time.run_requests.values()), 8)
        self.assertLessEqual(max(six_hours_late.run_requests.values()), 8)
        self.assertGreater(
            six_hours_late.average_requests_per_day,
            on_time.average_requests_per_day,
        )


if __name__ == "__main__":
    unittest.main()
