import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.connection_checker import JourneyValidationError, check_journey
from app.delay_predictor import predict_delay
from app.training_data import OBSERVED_TRAINING_VIEW_SQL

PREDICTION_TIME = datetime.fromisoformat("2026-12-05T12:00:00+00:00")
CATALOG = {
    "1": {
        "trainNumber": "1",
        "runDays": ["fri"],
        "schedule": [
            {
                "sequence": 1,
                "stationCode": "SRC",
                "isHalt": True,
                "arrival": None,
                "arrivalDay": None,
                "departure": "22:00",
                "departureDay": 1,
            },
            {
                "sequence": 2,
                "stationCode": "BOARD",
                "isHalt": True,
                "arrival": "00:10",
                "arrivalDay": 2,
                "departure": "00:15",
                "departureDay": 2,
            },
            {
                "sequence": 3,
                "stationCode": "CHANGE",
                "isHalt": True,
                "arrival": "01:00",
                "arrivalDay": 2,
                "departure": "01:05",
                "departureDay": 2,
            },
        ],
    },
    "2": {
        "trainNumber": "2",
        "runDays": ["sat"],
        "schedule": [
            {
                "sequence": 1,
                "stationCode": "CHANGE",
                "isHalt": True,
                "arrival": None,
                "arrivalDay": None,
                "departure": "01:45",
                "departureDay": 1,
            },
            {
                "sequence": 2,
                "stationCode": "DEST",
                "isHalt": True,
                "arrival": "04:00",
                "arrivalDay": 1,
                "departure": None,
                "departureDay": None,
            },
        ],
    },
}


def _alternative_catalog() -> dict[str, dict[str, object]]:
    return {
        **CATALOG,
        "3": {
            "trainNumber": "3",
            "runDays": ["fri"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "03:00",
                    "departureDay": 2,
                },
                {
                    "sequence": 2,
                    "stationCode": "DEST",
                    "isHalt": True,
                    "arrival": "05:00",
                    "arrivalDay": 2,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
        "4": {
            "trainNumber": "4",
            "runDays": ["sat"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "04:00",
                    "departureDay": 1,
                },
                {
                    "sequence": 2,
                    "stationCode": "DEST",
                    "isHalt": True,
                    "arrival": "04:30",
                    "arrivalDay": 1,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
        "5": {
            "trainNumber": "5",
            "runDays": ["sun"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "05:30",
                    "departureDay": 1,
                },
                {
                    "sequence": 2,
                    "stationCode": "DEST",
                    "isHalt": True,
                    "arrival": "07:00",
                    "arrivalDay": 1,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
        "6": {
            "trainNumber": "6",
            "runDays": ["sat"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "05:00",
                    "departureDay": 2,
                },
                {
                    "sequence": 2,
                    "stationCode": "DEST",
                    "isHalt": True,
                    "arrival": "07:00",
                    "arrivalDay": 2,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
        "7": {
            "trainNumber": "7",
            "runDays": ["fri"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "BOARD",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "23:00",
                    "departureDay": 1,
                },
                {
                    "sequence": 2,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": "00:30",
                    "arrivalDay": 2,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
        "8": {
            "trainNumber": "8",
            "runDays": ["fri"],
            "schedule": [
                {
                    "sequence": 1,
                    "stationCode": "BOARD",
                    "isHalt": True,
                    "arrival": None,
                    "arrivalDay": None,
                    "departure": "17:00",
                    "departureDay": 1,
                },
                {
                    "sequence": 2,
                    "stationCode": "CHANGE",
                    "isHalt": True,
                    "arrival": "18:30",
                    "arrivalDay": 1,
                    "departure": None,
                    "departureDay": None,
                },
            ],
        },
    }


class PredictorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "training.sqlite3"
        self.connection = sqlite3.connect(self.database_path)
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.connection.executescript(
            """CREATE TABLE train_snapshots (
                   train_number TEXT, start_date TEXT, station_code TEXT,
                   sequence INTEGER, scheduled_arrival TEXT, actual_arrival TEXT,
                   arrival_delay INTEGER, scheduled_departure TEXT,
                   actual_departure TEXT, departure_delay INTEGER,
                   provenance TEXT, last_updated_at TEXT, fetched_at TEXT
               );"""
            + OBSERVED_TRAINING_VIEW_SQL
        )
        self.connection.commit()

    def test_predictor_excludes_target_run_and_later_fetched_data(self) -> None:
        for day, delay in zip(
            ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"),
            (10, 20, 30, 40, 50),
        ):
            self._insert_event(
                "1",
                day,
                "CHANGE",
                3,
                "arrival",
                delay,
                f"{day}T12:00:00+00:00",
            )
        self._insert_event(
            "1",
            "2026-12-04",
            "CHANGE",
            3,
            "arrival",
            999,
            "2026-12-04T21:00:00+00:00",
            actual_time="2026-12-05T01:20:00+05:30",
        )
        self._insert_event(
            "1",
            "2026-12-03",
            "CHANGE",
            3,
            "arrival",
            888,
            "2026-12-05T13:00:00+00:00",
        )
        self._insert_event(
            "1",
            "2026-12-04",
            "BOARD",
            2,
            "departure",
            77,
            "2026-12-04T18:50:00+00:00",
            actual_time="2026-12-05T00:18:00+05:30",
        )
        self.connection.commit()

        estimate = predict_delay(
            self.connection,
            CATALOG,
            "1",
            "CHANGE",
            date(2026, 12, 4),
            "arrival",
            datetime.fromisoformat("2026-12-04T21:30:00+00:00"),
        )

        self.assertEqual(estimate.sample_count, 5)
        self.assertEqual(estimate.p50_delay_minutes, 30.0)
        self.assertEqual(estimate.confidence, "low")
        latest = next(
            evidence
            for evidence in estimate.evidence_used
            if evidence["kind"] == "latest_observed_event_in_target_run"
        )
        self.assertEqual(latest["delay_minutes"], 77)
        self.assertIsNone(latest["applied_adjustment_minutes"])

    def test_latest_run_delay_shifts_history_only_with_comparable_observations(self) -> None:
        for day, target_delay, upstream_delay in zip(
            ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"),
            (10, 20, 30, 40, 50),
            (0, 10, 20, 30, 40),
        ):
            self._insert_event(
                "1", day, "CHANGE", 3, "arrival", target_delay, f"{day}T12:00:00+00:00"
            )
            self._insert_event(
                "1", day, "BOARD", 2, "departure", upstream_delay, f"{day}T12:00:00+00:00"
            )
        self._insert_event(
            "1",
            "2026-12-04",
            "BOARD",
            2,
            "departure",
            40,
            "2026-12-04T18:50:00+00:00",
            actual_time="2026-12-05T00:18:00+05:30",
        )
        self.connection.commit()

        estimate = predict_delay(
            self.connection,
            CATALOG,
            "1",
            "CHANGE",
            date(2026, 12, 4),
            "arrival",
            datetime.fromisoformat("2026-12-04T21:30:00+00:00"),
        )

        self.assertEqual(estimate.p50_delay_minutes, 50.0)
        latest = estimate.evidence_used[-1]
        self.assertEqual(latest["applied_adjustment_minutes"], 20.0)

    def test_one_or_two_samples_are_insufficient_and_do_not_get_percentiles(self) -> None:
        for day, delay in (("2026-12-01", 12), ("2026-12-02", 18)):
            self._insert_event(
                "1", day, "CHANGE", 3, "arrival", delay, f"{day}T12:00:00+00:00"
            )
        self.connection.commit()

        estimate = predict_delay(
            self.connection,
            CATALOG,
            "1",
            "CHANGE",
            date(2026, 12, 6),
            "arrival",
            PREDICTION_TIME,
        )

        self.assertEqual(estimate.sample_count, 2)
        self.assertEqual(estimate.confidence, "insufficient")
        self.assertIsNone(estimate.p10_delay_minutes)
        self.assertIsNone(estimate.p50_delay_minutes)
        self.assertIsNone(estimate.p90_delay_minutes)

    def test_missing_observed_delays_are_not_converted_to_zero(self) -> None:
        for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
            self._insert_event(
                "1", day, "CHANGE", 3, "arrival", None, f"{day}T12:00:00+00:00"
            )
        self.connection.commit()

        estimate = predict_delay(
            self.connection,
            CATALOG,
            "1",
            "CHANGE",
            date(2026, 12, 6),
            "arrival",
            PREDICTION_TIME,
        )

        self.assertEqual(estimate.sample_count, 0)
        self.assertEqual(estimate.confidence, "insufficient")
        self.assertIsNone(estimate.p50_delay_minutes)

    def test_nearest_earlier_halt_fallback_is_labelled_low_confidence(self) -> None:
        for day, delay in zip(
            ("2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"),
            (4, 8, 12, 16, 20),
        ):
            self._insert_event(
                "1", day, "BOARD", 2, "arrival", delay, f"{day}T12:00:00+00:00"
            )
        self.connection.commit()

        estimate = predict_delay(
            self.connection,
            CATALOG,
            "1",
            "CHANGE",
            date(2026, 12, 6),
            "arrival",
            PREDICTION_TIME,
        )

        self.assertEqual(estimate.sample_count, 5)
        self.assertEqual(estimate.confidence, "low")
        self.assertEqual(estimate.evidence_used[0]["kind"], "requested_station_history")
        self.assertEqual(estimate.evidence_used[1]["kind"], "earlier_halt_fallback")
        self.assertEqual(estimate.evidence_used[1]["station_code"], "BOARD")

    def test_connection_converts_overnight_dates_and_returns_unknown_without_data(self) -> None:
        result = check_journey(
            self.connection,
            CATALOG,
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=PREDICTION_TIME,
        )

        self.assertEqual(result["first_train"]["train_name"], "1")
        self.assertEqual(result["second_train"]["train_name"], "2")
        self.assertEqual(result["first_train"]["source_departure_date"], "2026-12-04")
        self.assertEqual(
            result["first_train"]["boarding_at"],
            "2026-12-05T00:15:00+05:30",
        )
        self.assertEqual(result["second_train"]["source_departure_date"], "2026-12-05")
        self.assertEqual(result["scheduled_buffer_minutes"], 45)
        self.assertTrue(result["scheduled_buffer_meets_minimum"])
        self.assertEqual(result["miss_probability_percent"], "unknown")
        self.assertEqual(result["risk_level"], "unknown")
        self.assertIsNone(result["weather_forecasts"]["first_train_arrival"])
        self.assertFalse(result["weather_forecasts"]["effect_applied"])

    def test_connection_and_alternatives_return_cached_train_names(self) -> None:
        catalog = _alternative_catalog()
        catalog["1"] = {**catalog["1"], "trainName": "Fixture First"}
        catalog["2"] = {**catalog["2"], "trainName": "Fixture Second"}
        catalog["4"] = {**catalog["4"], "trainName": "Fixture Later"}

        result = check_journey(
            self.connection,
            catalog,
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=datetime.fromisoformat("2026-12-04T18:00:00+05:30"),
            include_alternatives=True,
        )

        self.assertEqual(result["first_train"]["train_name"], "Fixture First")
        self.assertEqual(result["second_train"]["train_name"], "Fixture Second")
        later = result["alternatives"]["later_second_trains"]["unknown_risk_options"]
        self.assertEqual(later[0]["train_number"], "4")
        self.assertEqual(later[0]["train_name"], "Fixture Later")

    def test_running_day_and_station_order_are_validated(self) -> None:
        invalid_days = {
            **CATALOG,
            "2": {**CATALOG["2"], "runDays": ["sun"]},
        }
        with self.assertRaisesRegex(JourneyValidationError, "does not run"):
            check_journey(
                self.connection,
                invalid_days,
                first_train="1",
                boarding_station="BOARD",
                change_station="CHANGE",
                second_train="2",
                destination="DEST",
                boarding_date=date(2026, 12, 5),
                prediction_time=PREDICTION_TIME,
            )

        with self.assertRaisesRegex(JourneyValidationError, "must halt"):
            check_journey(
                self.connection,
                CATALOG,
                first_train="1",
                boarding_station="CHANGE",
                change_station="BOARD",
                second_train="2",
                destination="DEST",
                boarding_date=date(2026, 12, 5),
                prediction_time=PREDICTION_TIME,
            )

    def test_short_scheduled_buffer_is_flagged_even_when_probability_is_unknown(self) -> None:
        short_second = {
            **CATALOG,
            "2": {
                **CATALOG["2"],
                "schedule": [
                    {
                        **CATALOG["2"]["schedule"][0],
                        "departure": "01:20",
                    },
                    CATALOG["2"]["schedule"][1],
                ],
            },
        }
        result = check_journey(
            self.connection,
            short_second,
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=PREDICTION_TIME,
        )
        self.assertEqual(result["scheduled_buffer_minutes"], 20)
        self.assertFalse(result["scheduled_buffer_meets_minimum"])
        self.assertEqual(result["miss_probability_percent"], "unknown")
        self.assertTrue(any("below the required 30 minutes" in warning for warning in result["warnings"]))

    def test_unknown_risk_alternatives_are_separate_and_sorted(self) -> None:
        result = check_journey(
            self.connection,
            _alternative_catalog(),
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=datetime.fromisoformat("2026-12-04T18:00:00+05:30"),
            include_alternatives=True,
        )

        alternatives = result["alternatives"]
        later = alternatives["later_second_trains"]
        self.assertTrue(alternatives["searched"])
        self.assertTrue(alternatives["requested"])
        self.assertIn("unknown_risk_requested", alternatives["triggered_by"])
        self.assertEqual(later["known_risk_options"], [])
        self.assertEqual(
            [option["train_number"] for option in later["unknown_risk_options"]],
            ["4", "3"],
        )
        self.assertEqual(
            [option["train_name"] for option in later["unknown_risk_options"]],
            ["4", "3"],
        )
        overnight = later["unknown_risk_options"][1]
        self.assertEqual(overnight["source_departure_date"], "2026-12-04")
        self.assertEqual(overnight["departure_at"], "2026-12-05T03:00:00+05:30")
        self.assertEqual(overnight["risk_level"], "unknown")
        self.assertEqual(overnight["miss_probability_percent"], "unknown")
        self.assertEqual(overnight["seat_availability"], "not checked")
        self.assertTrue(
            all(
                option["scheduled_buffer_minutes"] >= 30
                and option["departure_station"] == "CHANGE"
                for option in later["unknown_risk_options"]
            )
        )
        self.assertNotIn(
            "5",
            [option["train_number"] for option in later["unknown_risk_options"]],
        )
        self.assertLessEqual(
            len(later["known_risk_options"]) + len(later["unknown_risk_options"]),
            3,
        )

    def test_known_risk_alternatives_rank_by_probability_before_arrival(self) -> None:
        catalog = _alternative_catalog()
        for day in (
            "2026-11-28",
            "2026-11-29",
            "2026-11-30",
            "2026-12-01",
            "2026-12-02",
        ):
            self._insert_event(
                "1", day, "CHANGE", 3, "arrival", 0, f"{day}T12:00:00+00:00"
            )
            self._insert_event(
                "3", day, "CHANGE", 1, "departure", -180, f"{day}T12:00:00+00:00"
            )
            self._insert_event(
                "4", day, "CHANGE", 1, "departure", 0, f"{day}T12:00:00+00:00"
            )
        self.connection.commit()

        result = check_journey(
            self.connection,
            catalog,
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=datetime.fromisoformat("2026-12-04T18:00:00+05:30"),
            include_alternatives=True,
        )
        known = result["alternatives"]["later_second_trains"]["known_risk_options"]

        self.assertEqual([option["train_number"] for option in known], ["4", "3"])
        self.assertEqual([option["risk_level"] for option in known], ["green", "red"])
        self.assertLess(
            known[0]["miss_probability_percent"],
            known[1]["miss_probability_percent"],
        )

    def test_alternatives_never_suggest_past_departures(self) -> None:
        now = datetime.fromisoformat("2026-12-05T03:30:00+05:30")
        result = check_journey(
            self.connection,
            _alternative_catalog(),
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=now,
            include_alternatives=True,
        )
        options = result["alternatives"]["later_second_trains"]["unknown_risk_options"]

        self.assertEqual([option["train_number"] for option in options], ["4"])
        self.assertTrue(
            all(
                datetime.fromisoformat(option["departure_at"]) >= now
                for option in options
            )
        )
        self.assertEqual(
            result["alternatives"]["earlier_first_trains"]["unknown_risk_options"],
            [],
        )

    def test_earlier_first_alternative_boarding_must_be_in_the_future(self) -> None:
        now = datetime.fromisoformat("2026-12-04T18:00:00+05:30")
        result = check_journey(
            self.connection,
            _alternative_catalog(),
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=now,
            include_alternatives=True,
        )
        options = result["alternatives"]["earlier_first_trains"]["unknown_risk_options"]

        self.assertEqual([option["train_number"] for option in options], ["7"])
        self.assertEqual(options[0]["departure_at"], "2026-12-04T23:00:00+05:30")
        self.assertGreaterEqual(datetime.fromisoformat(options[0]["departure_at"]), now)

    def test_empty_alternative_search_returns_reason(self) -> None:
        result = check_journey(
            self.connection,
            CATALOG,
            first_train="1",
            boarding_station="BOARD",
            change_station="CHANGE",
            second_train="2",
            destination="DEST",
            boarding_date=date(2026, 12, 5),
            minimum_transfer_minutes=30,
            prediction_time=datetime.fromisoformat("2026-12-04T18:00:00+05:30"),
            include_alternatives=True,
        )

        alternatives = result["alternatives"]
        self.assertTrue(alternatives["searched"])
        self.assertEqual(alternatives["later_second_trains"]["unknown_risk_options"], [])
        self.assertEqual(alternatives["earlier_first_trains"]["known_risk_options"], [])
        self.assertIn("No alternatives met", alternatives["reason"])
        self.assertIn("No local-catalog train met", alternatives["later_second_trains"]["reason"])

    def _insert_event(
        self,
        train_number: str,
        start_date: str,
        station_code: str,
        sequence: int,
        event_type: str,
        delay: int | None,
        fetched_at: str,
        *,
        actual_time: str | None = None,
    ) -> None:
        actual_time = actual_time or f"{start_date}T16:00:00+05:30"
        if event_type == "arrival":
            scheduled_arrival = f"{start_date}T15:00:00+05:30"
            scheduled_departure = None
            actual_arrival = actual_time
            actual_departure = None
            arrival_delay = delay
            departure_delay = None
        else:
            scheduled_arrival = None
            scheduled_departure = f"{start_date}T15:00:00+05:30"
            actual_arrival = None
            actual_departure = actual_time
            arrival_delay = None
            departure_delay = delay
        self.connection.execute(
            """INSERT INTO train_snapshots
               (train_number, start_date, station_code, sequence,
                scheduled_arrival, actual_arrival, arrival_delay,
                scheduled_departure, actual_departure, departure_delay,
                provenance, last_updated_at, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'observed', ?, ?)""",
            (
                train_number,
                start_date,
                station_code,
                sequence,
                scheduled_arrival,
                actual_arrival,
                arrival_delay,
                scheduled_departure,
                actual_departure,
                departure_delay,
                fetched_at,
                fetched_at,
            ),
        )


if __name__ == "__main__":
    unittest.main()
