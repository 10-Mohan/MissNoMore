import logging
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(SCRIPTS_DIR))

from app.collector import DueRun, create_tables
from app.models import TrainRunState
from app.railradar import (
    RateLimitBackoff,
    RailRadarNetworkError,
    RailRadarRateLimitError,
)
from collect_delays import run_due


class DueCollectorResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.engine = create_engine(
            URL.create(
                "sqlite",
                database=str(Path(self.temp_dir.name) / "collector.sqlite3"),
            )
        )
        create_tables(self.engine)
        self.addCleanup(self.engine.dispose)
        self.now = datetime(2026, 12, 6, 3, 45, tzinfo=timezone.utc)
        self.runs = [
            DueRun(
                train_number=number,
                start_date="2026-12-06",
                scheduled_departure=self.now - timedelta(hours=5),
                scheduled_arrival=self.now + timedelta(hours=1),
                deadline=self.now + timedelta(hours=7),
                due_at=self.now,
                attempt_count=0,
                due=True,
                final_fetch=index == 0,
            )
            for index, number in enumerate(("12417", "12418"))
        ]
        self.client = Mock()
        self.client.usage_today.return_value = (0, 0)
        self.client.backoff_status.return_value = None
        self.logger = Mock(spec=logging.Logger)
        self.patches = [
            patch("collect_delays.engine", self.engine),
            patch(
                "collect_delays.load_train_catalog",
                return_value={"12417": {}, "12418": {}},
            ),
            patch("collect_delays.plan_due_runs", return_value=self.runs),
            patch("collect_delays.select_due_runs", return_value=self.runs),
        ]
        for mocked in self.patches:
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_network_failure_stops_cycle_and_restores_run_attempt(self) -> None:
        with patch(
            "collect_delays.collect_train",
            side_effect=RailRadarNetworkError("/trains/12417/live", "getaddrinfo failed"),
        ) as collect_train:
            outcome = run_due(self.client, ["12417", "12418"], self.logger)

        self.assertEqual(outcome.stopped_reason, "network")
        self.assertEqual(collect_train.call_count, 1)
        with Session(self.engine) as session:
            state = session.get(TrainRunState, ("12417", "2026-12-06"))
            self.assertIsNotNone(state)
            self.assertEqual(state.attempt_count, 0)
            self.assertIn("getaddrinfo failed", state.last_error)
            next_poll = datetime.fromisoformat(state.next_poll_at)
            last_attempt = datetime.fromisoformat(state.last_attempt_at)
            self.assertEqual(next_poll - last_attempt, timedelta(minutes=15))

    def test_http_429_stops_cycle_and_keeps_conservative_attempt_count(self) -> None:
        backoff = RateLimitBackoff(
            retry_at=self.now + timedelta(minutes=20),
            blocked_reason=None,
            failure_count=1,
            headers={"Retry-After": "1200"},
        )
        error = RailRadarRateLimitError("/trains/12417/live", "quota response", backoff)
        with patch("collect_delays.collect_train", side_effect=error) as collect_train:
            outcome = run_due(self.client, ["12417", "12418"], self.logger)

        self.assertEqual(outcome.stopped_reason, "rate-limit")
        self.assertEqual(collect_train.call_count, 1)
        with Session(self.engine) as session:
            state = session.get(TrainRunState, ("12417", "2026-12-06"))
            self.assertEqual(state.attempt_count, 1)
            self.assertIn("quota response", state.last_error)


if __name__ == "__main__":
    unittest.main()
