import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.railradar import (
    AutomaticRequestLimitExceeded,
    DAILY_REQUEST_LIMIT,
    DailyRequestLimitExceeded,
    RailRadarClient,
    RailRadarBackoffActive,
    RailRadarHTTPError,
    RailRadarNetworkError,
    RailRadarRateLimitError,
    IST,
    _PersistentRateLimiter,
    _read_api_key,
)


class FakeResponse:
    status = 200

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class RailRadarClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database = Path(self.temp_dir.name) / "usage.sqlite3"

    def test_train_call_uses_bearer_auth_and_caches_raw_body(self) -> None:
        with patch("app.railradar.urlopen", return_value=FakeResponse(b'{"raw":true}')) as opener:
            client = RailRadarClient(
                "secret-value",
                usage_database=self.database,
            )
            first = client.get_train("12417")
            second = client.get_train("12417")

        self.assertEqual(first, b'{"raw":true}')
        self.assertEqual(second, first)
        self.assertEqual(opener.call_count, 1)
        request = opener.call_args.args[0]
        self.assertIsInstance(request, Request)
        self.assertEqual(request.full_url, "https://api.railradar.in/v1/trains/12417")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-value")
        self.assertEqual(opener.call_args.kwargs["timeout"], 10)

    def test_live_and_between_endpoints_are_encoded_and_cache_can_be_bypassed(self) -> None:
        with patch("app.railradar.urlopen", return_value=FakeResponse(b"{}")) as opener:
            client = RailRadarClient("key", usage_database=self.database)
            client.get_live_train(
                "12417",
                date="2026-12-04",
                use_cache=False,
            )
            client.get_trains_between("NDLS", "CNB", use_cache=False)

        self.assertEqual(
            [call.args[0].full_url for call in opener.call_args_list],
            [
                "https://api.railradar.in/v1/trains/12417/live?date=2026-12-04",
                "https://api.railradar.in/v1/trains/between/NDLS/CNB",
            ],
        )

    def test_live_run_date_requires_iso_format(self) -> None:
        client = RailRadarClient("key", usage_database=self.database)
        with self.assertRaises(ValueError):
            client.get_live_train("12417", date="04-12-2026")

    def test_automatic_requests_have_a_separate_daily_cap(self) -> None:
        now = datetime.now(timezone.utc).timestamp()
        limiter = _PersistentRateLimiter(
            self.database,
            automatic_daily_limit=1,
            clock=lambda: now,
            sleep=lambda _: None,
        )
        limiter.acquire(automatic=True)
        with self.assertRaises(AutomaticRequestLimitExceeded):
            limiter.acquire(automatic=True)
        limiter.acquire()
        self.assertEqual(limiter.usage_today(), (2, 1))

    def test_transient_http_error_retries_and_is_counted(self) -> None:
        headers = Message()
        error = HTTPError(
            "https://api.railradar.in/v1/trains/12417",
            503,
            "Unavailable",
            headers,
            None,
        )
        with patch(
            "app.railradar.urlopen",
            side_effect=[error, FakeResponse(b"{}")],
        ) as opener:
            client = RailRadarClient(
                "key",
                usage_database=self.database,
                sleep=lambda _: None,
            )
            self.assertEqual(client.get_train("12417"), b"{}")

        self.assertEqual(opener.call_count, 2)
        with closing(sqlite3.connect(self.database)) as connection:
            count = connection.execute(
                "SELECT request_count FROM railradar_daily_counts"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_daily_limit_blocks_request_before_network_call(self) -> None:
        now = datetime.now(timezone.utc).timestamp()
        day = datetime.fromtimestamp(now, timezone.utc).astimezone(IST).date().isoformat()
        _PersistentRateLimiter(
            self.database,
            clock=lambda: now,
            sleep=lambda _: None,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO railradar_daily_counts (day, request_count) VALUES (?, ?)",
                (day, DAILY_REQUEST_LIMIT),
            )
            connection.commit()

        with patch("app.railradar.urlopen") as opener:
            client = RailRadarClient(
                "key",
                usage_database=self.database,
                clock=lambda: now,
                sleep=lambda _: None,
            )
            with self.assertRaises(DailyRequestLimitExceeded):
                client.get_train("12417")

        opener.assert_not_called()

    def test_minute_limit_waits_for_a_rolling_minute_slot(self) -> None:
        now = [1_700_000_000.0]
        sleeps: list[float] = []

        def advance_clock(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        limiter = _PersistentRateLimiter(
            self.database,
            daily_limit=3,
            minute_limit=1,
            clock=lambda: now[0],
            sleep=advance_clock,
        )
        limiter.acquire()
        limiter.acquire()

        self.assertEqual(sleeps, [60.0])
        with closing(sqlite3.connect(self.database)) as connection:
            count = connection.execute(
                "SELECT request_count FROM railradar_daily_counts"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_api_key_is_read_from_env_file_without_logging_it(self) -> None:
        env_file = Path(self.temp_dir.name) / ".env"
        env_file.write_text('RAILRADAR_API_KEY="test-key"\n', encoding="utf-8")
        self.assertEqual(_read_api_key(env_file), "test-key")

    def test_non_retryable_http_error_is_reported_without_response_body(self) -> None:
        headers = Message()
        error = HTTPError(
            "https://api.railradar.in/v1/trains/12417",
            401,
            "Unauthorized",
            headers,
            None,
        )
        with patch("app.railradar.urlopen", side_effect=error):
            client = RailRadarClient(
                "key",
                usage_database=self.database,
                max_retries=0,
            )
            with self.assertRaises(RailRadarHTTPError) as raised:
                client.get_train("12417")

        self.assertEqual(raised.exception.status_code, 401)
        self.assertNotIn("key", str(raised.exception))

    def test_network_failure_is_classified_and_quota_accounting_stays_conservative(self) -> None:
        with patch(
            "app.railradar.urlopen",
            side_effect=URLError("getaddrinfo failed"),
        ) as opener:
            client = RailRadarClient(
                "secret-value",
                usage_database=self.database,
                max_retries=0,
            )
            with self.assertRaises(RailRadarNetworkError) as raised:
                client.get_train("12417", use_cache=False)

        self.assertEqual(opener.call_count, 1)
        self.assertIn("getaddrinfo failed", str(raised.exception))
        self.assertNotIn("secret-value", str(raised.exception))
        self.assertEqual(client.usage_today(), (1, 0))

    def test_retry_after_backoff_persists_across_calls_and_clears_on_success(self) -> None:
        now = [datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc).timestamp()]
        headers = Message()
        headers["Retry-After"] = "120"
        headers["X-RateLimit-Remaining-Min"] = "8"
        limited = HTTPError(
            "https://api.railradar.in/v1/trains/12417",
            429,
            "Too Many Requests",
            headers,
            BytesIO(b'{"error":{"message":"slow down secret-value"}}'),
        )
        with patch(
            "app.railradar.urlopen",
            side_effect=[limited, FakeResponse(b'{"ok":true}')],
        ) as opener:
            client = RailRadarClient(
                "secret-value",
                usage_database=self.database,
                max_retries=0,
                clock=lambda: now[0],
            )
            with self.assertRaises(RailRadarRateLimitError) as raised:
                client.get_train("12417", use_cache=False)

            self.assertEqual(
                raised.exception.backoff.retry_at.timestamp(),
                now[0] + 120,
            )
            self.assertNotIn("secret-value", str(raised.exception))
            now[0] += 60
            with self.assertRaises(RailRadarBackoffActive):
                client.get_train("12417", use_cache=False)
            self.assertEqual(opener.call_count, 1)
            self.assertEqual(client.usage_today(), (1, 0))

            now[0] += 61
            self.assertEqual(client.get_train("12417", use_cache=False), b'{"ok":true}')
            self.assertIsNone(client.backoff_status())

        self.assertEqual(opener.call_count, 2)
        self.assertEqual(client.usage_today(), (2, 0))

    def test_monthly_exhaustion_stays_blocked_until_explicitly_cleared(self) -> None:
        now = [datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc).timestamp()]
        headers = Message()
        headers["X-RateLimit-Remaining-Month"] = "0"
        headers["X-RateLimit-Remaining-Min"] = "9"
        limited = HTTPError(
            "https://api.railradar.in/v1/trains/12417",
            429,
            "Too Many Requests",
            headers,
            BytesIO(b'{"error":{"message":"monthly quota exhausted"}}'),
        )
        with patch(
            "app.railradar.urlopen",
            side_effect=[limited, FakeResponse(b"{}")],
        ) as opener:
            client = RailRadarClient(
                "key",
                usage_database=self.database,
                max_retries=0,
                clock=lambda: now[0],
            )
            with self.assertRaises(RailRadarRateLimitError):
                client.get_train("12417", use_cache=False)
            self.assertIn("monthly quota exhausted", client.backoff_status().blocked_reason)
            with self.assertRaises(RailRadarBackoffActive):
                client.get_train("12417", use_cache=False)
            self.assertEqual(opener.call_count, 1)

            client.clear_backoff()
            self.assertEqual(client.get_train("12417", use_cache=False), b"{}")

        self.assertEqual(opener.call_count, 2)


if __name__ == "__main__":
    unittest.main()
