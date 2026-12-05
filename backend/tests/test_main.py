import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from app.main import _tracked_trains_from_catalog


class TrackedTrainsEndpointTests(unittest.TestCase):
    def test_returns_only_ordered_halts_and_running_days(self) -> None:
        catalog = {
            "12417": {
                "runDays": ["mon", "wed"],
                "schedule": [
                    {
                        "sequence": 3,
                        "stationCode": "CNB",
                        "stationName": "Kanpur Central",
                        "isHalt": True,
                        "arrival": "09:15",
                        "arrivalDay": 2,
                        "departure": "09:20",
                        "departureDay": 2,
                    },
                    {
                        "sequence": 2,
                        "stationCode": "PASS",
                        "stationName": "Pass-through",
                        "isHalt": False,
                        "arrival": "08:00",
                        "arrivalDay": 1,
                        "departure": "08:00",
                        "departureDay": 1,
                    },
                    {
                        "sequence": 1,
                        "stationCode": "ALJN",
                        "stationName": "Aligarh Jn",
                        "isHalt": True,
                        "arrival": None,
                        "arrivalDay": None,
                        "departure": "06:00",
                        "departureDay": 1,
                    },
                ],
            }
        }

        result = _tracked_trains_from_catalog(["12417"], catalog)

        self.assertEqual(result[0]["train_number"], "12417")
        self.assertEqual(result[0]["train_name"], "12417")
        self.assertEqual(result[0]["running_days"], ["mon", "wed"])
        self.assertEqual(
            [station["code"] for station in result[0]["stations"]],
            ["ALJN", "CNB"],
        )
        self.assertEqual(result[0]["stations"][0]["departure"], "06:00")
        self.assertIsNone(result[0]["stations"][0]["arrival"])

    def test_returns_catalog_train_name_when_available(self) -> None:
        catalog = {
            "12417": {
                "trainName": "Fixture Express",
                "runDays": ["mon"],
                "schedule": [
                    {
                        "sequence": 1,
                        "stationCode": "ALJN",
                        "stationName": "Aligarh Jn",
                        "isHalt": True,
                        "arrival": None,
                        "arrivalDay": None,
                        "departure": "06:00",
                        "departureDay": 1,
                    }
                ],
            }
        }

        result = _tracked_trains_from_catalog(["12417"], catalog)

        self.assertEqual(result[0]["train_name"], "Fixture Express")

    def test_missing_tracked_train_fails_explicitly(self) -> None:
        with self.assertRaisesRegex(ValueError, "12417 has no cached details"):
            _tracked_trains_from_catalog(["12417"], {})


if __name__ == "__main__":
    unittest.main()
