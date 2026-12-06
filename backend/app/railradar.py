import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import date as date_type
from datetime import datetime, timezone
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API_BASE_URL = "https://api.railradar.in/v1"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
IST = ZoneInfo("Asia/Kolkata")
DAILY_REQUEST_LIMIT = 300
AUTOMATIC_DAILY_REQUEST_LIMIT = 240
MINUTE_REQUEST_LIMIT = 10
REQUEST_TIMEOUT_SECONDS = 10
DEFAULT_CACHE_TTL_SECONDS = 30
RATE_LIMIT_BACKOFF_BASE_SECONDS = 15 * 60
RATE_LIMIT_BACKOFF_MAX_SECONDS = 6 * 60 * 60
RATE_LIMIT_HEADERS = (
    "X-RateLimit-Limit-Month",
    "X-RateLimit-Remaining-Month",
    "X-RateLimit-Limit-Min",
    "X-RateLimit-Remaining-Min",
    "Retry-After",
    "Date",
)


class RailRadarError(Exception):
    """Base exception for RailRadar client errors."""


class RailRadarConfigurationError(RailRadarError):
    """Raised when the API key is unavailable."""


class DailyRequestLimitExceeded(RailRadarError):
    """Raised when the local daily request budget has been used."""


class AutomaticRequestLimitExceeded(DailyRequestLimitExceeded):
    """Raised when the automatic polling budget has been used."""


class RailRadarHTTPError(RailRadarError):
    def __init__(self, status_code: int, endpoint: str) -> None:
        self.status_code = status_code
        self.endpoint = endpoint
        super().__init__(f"RailRadar returned HTTP {status_code} for {endpoint}")


@dataclass(frozen=True)
class RateLimitBackoff:
    retry_at: datetime | None
    blocked_reason: str | None
    failure_count: int
    headers: dict[str, str]

    def is_active(self, now: float) -> bool:
        return bool(self.blocked_reason) or (
            self.retry_at is not None and self.retry_at.timestamp() > now
        )


class RailRadarRateLimitError(RailRadarHTTPError):
    def __init__(
        self,
        endpoint: str,
        message: str,
        backoff: RateLimitBackoff,
    ) -> None:
        self.message = message
        self.backoff = backoff
        super().__init__(429, endpoint)

    def __str__(self) -> str:
        return f"RailRadar rate limited {self.endpoint}: {self.message}"


class RailRadarNetworkError(RailRadarError):
    def __init__(self, endpoint: str, message: str) -> None:
        self.endpoint = endpoint
        self.message = message
        super().__init__(f"RailRadar network request failed for {endpoint}: {message}")


class RailRadarBackoffActive(RailRadarError):
    def __init__(self, backoff: RateLimitBackoff) -> None:
        self.backoff = backoff
        if backoff.blocked_reason:
            message = backoff.blocked_reason
        else:
            message = f"retry after {backoff.retry_at.isoformat()}"
        super().__init__(f"RailRadar backoff is active: {message}")


def _read_api_key(env_file: Path | None = None) -> str:
    if env_file is not None:
        env_files = (env_file,)
    else:
        root_env = PROJECT_ROOT / ".env"
        backend_env = PROJECT_ROOT / "backend" / ".env"
        env_files = (root_env,) if root_env.exists() else (backend_env,)

    for path in env_files:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export ") :]
            name, separator, value = stripped.partition("=")
            if separator and name.strip() == "RAILRADAR_API_KEY":
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if value:
                    return value

    raise RailRadarConfigurationError(
        "RAILRADAR_API_KEY was not found in the project .env file."
    )


class _PersistentRateLimiter:
    def __init__(
        self,
        database_path: Path,
        daily_limit: int = DAILY_REQUEST_LIMIT,
        automatic_daily_limit: int = AUTOMATIC_DAILY_REQUEST_LIMIT,
        minute_limit: int = MINUTE_REQUEST_LIMIT,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.database_path = database_path
        self.daily_limit = daily_limit
        self.automatic_daily_limit = automatic_daily_limit
        self.minute_limit = minute_limit
        self.clock = clock
        self.sleep = sleep
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS railradar_daily_counts (
                    day TEXT PRIMARY KEY,
                    request_count INTEGER NOT NULL
                )"""
            )
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(railradar_daily_counts)"
                )
            }
            if "automatic_count" not in columns:
                connection.execute(
                    """ALTER TABLE railradar_daily_counts
                       ADD COLUMN automatic_count INTEGER NOT NULL DEFAULT 0"""
                )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS railradar_request_attempts (
                    id INTEGER PRIMARY KEY,
                    occurred_at REAL NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS railradar_backoff (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL,
                    blocked_reason TEXT,
                    error_message TEXT,
                    headers_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL DEFAULT 0
                )"""
            )
            connection.execute(
                "INSERT OR IGNORE INTO railradar_backoff (id) VALUES (1)"
            )
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def usage_today(self) -> tuple[int, int]:
        now = self.clock()
        local_day = datetime.fromtimestamp(now, timezone.utc).astimezone(IST).date().isoformat()
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT request_count, automatic_count
                   FROM railradar_daily_counts WHERE day = ?""",
                (local_day,),
            ).fetchone()
        return (row[0], row[1]) if row else (0, 0)

    def acquire(self, *, automatic: bool = False) -> None:
        while True:
            now = self.clock()
            local_day = datetime.fromtimestamp(now, timezone.utc).astimezone(IST).date().isoformat()
            wait_seconds = 0.0
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                backoff = self._read_backoff(connection)
                if backoff is not None and backoff.is_active(now):
                    connection.rollback()
                    raise RailRadarBackoffActive(backoff)
                connection.execute(
                    """INSERT OR IGNORE INTO railradar_daily_counts
                       (day, request_count, automatic_count) VALUES (?, 0, 0)""",
                    (local_day,),
                )
                daily_count, automatic_count = connection.execute(
                    """SELECT request_count, automatic_count
                       FROM railradar_daily_counts WHERE day = ?""",
                    (local_day,),
                ).fetchone()

                if automatic and automatic_count >= self.automatic_daily_limit:
                    raise AutomaticRequestLimitExceeded(
                        "RailRadar automatic polling limit of "
                        f"{self.automatic_daily_limit} requests reached for "
                        f"{local_day} (Asia/Kolkata)."
                    )
                if daily_count >= self.daily_limit:
                    raise DailyRequestLimitExceeded(
                        f"RailRadar daily limit of {self.daily_limit} requests reached "
                        f"for {local_day} (Asia/Kolkata)."
                    )

                minute_start = now - 60
                recent_count = connection.execute(
                    """SELECT COUNT(*) FROM railradar_request_attempts
                       WHERE occurred_at > ?""",
                    (minute_start,),
                ).fetchone()[0]
                if recent_count >= self.minute_limit:
                    oldest = connection.execute(
                        """SELECT MIN(occurred_at) FROM railradar_request_attempts
                           WHERE occurred_at > ?""",
                        (minute_start,),
                    ).fetchone()[0]
                    wait_seconds = max(0.01, oldest + 60 - now)
                    connection.commit()
                else:
                    connection.execute(
                        """UPDATE railradar_daily_counts SET
                           request_count = request_count + 1,
                           automatic_count = automatic_count + ?
                           WHERE day = ?""",
                        (int(automatic), local_day),
                    )
                    connection.execute(
                        "INSERT INTO railradar_request_attempts (occurred_at) VALUES (?)",
                        (now,),
                    )
                    connection.execute(
                        "DELETE FROM railradar_request_attempts WHERE occurred_at <= ?",
                        (minute_start,),
                    )
                    connection.commit()
                    return

            self.sleep(wait_seconds)

    def backoff_status(self) -> RateLimitBackoff | None:
        now = self.clock()
        with closing(self._connect()) as connection:
            backoff = self._read_backoff(connection)
        if backoff is not None and backoff.is_active(now):
            return backoff
        return None

    def record_rate_limit(
        self,
        headers: dict[str, str],
        error_message: str,
    ) -> RateLimitBackoff:
        now = self.clock()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read_backoff(connection)
            failure_count = (current.failure_count if current else 0) + 1
            retry_after = _parse_retry_after(headers.get("Retry-After"), now)
            monthly_remaining = _header_integer(
                headers.get("X-RateLimit-Remaining-Month")
            )
            minute_remaining = _header_integer(
                headers.get("X-RateLimit-Remaining-Min")
            )
            blocked_reason: str | None = None

            if retry_after is not None:
                retry_at = retry_after
            elif monthly_remaining == 0:
                retry_at = None
                blocked_reason = (
                    "monthly quota exhausted; wait for the next billing period "
                    "(reset time is not documented)"
                )
            elif minute_remaining == 0:
                response_time = _parse_http_date(headers.get("Date"))
                reference_time = response_time.timestamp() if response_time else now
                retry_at = max(
                    now,
                    math.floor(reference_time / 60) * 60 + 60,
                )
            else:
                delay = min(
                    RATE_LIMIT_BACKOFF_BASE_SECONDS * 2 ** (failure_count - 1),
                    RATE_LIMIT_BACKOFF_MAX_SECONDS,
                )
                retry_at = now + delay

            connection.execute(
                """UPDATE railradar_backoff SET
                   failure_count = ?, retry_at = ?, blocked_reason = ?,
                   error_message = ?, headers_json = ?, updated_at = ?
                   WHERE id = 1""",
                (
                    failure_count,
                    retry_at,
                    blocked_reason,
                    error_message[:500],
                    json.dumps(headers, sort_keys=True),
                    now,
                ),
            )
            connection.commit()
        return RateLimitBackoff(
            retry_at=(
                datetime.fromtimestamp(retry_at, timezone.utc)
                if retry_at is not None
                else None
            ),
            blocked_reason=blocked_reason,
            failure_count=failure_count,
            headers=headers,
        )

    def clear_backoff(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """UPDATE railradar_backoff SET
                   failure_count = 0, retry_at = NULL, blocked_reason = NULL,
                   error_message = NULL, headers_json = '{}', updated_at = ?
                   WHERE id = 1""",
                (self.clock(),),
            )
            connection.commit()

    @staticmethod
    def _read_backoff(
        connection: sqlite3.Connection,
    ) -> RateLimitBackoff | None:
        row = connection.execute(
            """SELECT failure_count, retry_at, blocked_reason, headers_json
               FROM railradar_backoff WHERE id = 1"""
        ).fetchone()
        if row is None:
            return None
        headers = json.loads(row[3] or "{}")
        return RateLimitBackoff(
            retry_at=(
                datetime.fromtimestamp(row[1], timezone.utc)
                if row[1] is not None
                else None
            ),
            blocked_reason=row[2],
            failure_count=row[0],
            headers=headers,
        )


class RailRadarClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        env_file: Path | None = None,
        usage_database: Path | None = None,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        max_retries: int = 2,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = api_key if api_key is not None else _read_api_key(env_file)
        if not self._api_key:
            raise RailRadarConfigurationError("RailRadar API key cannot be empty.")
        if cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds cannot be negative.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative.")

        self._cache_ttl_seconds = cache_ttl_seconds
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._clock = clock
        self._sleep = sleep
        self._cache: dict[str, tuple[float, bytes]] = {}
        self._cache_lock = Lock()
        database_path = usage_database or PROJECT_ROOT / ".railradar_usage.sqlite3"
        self._rate_limiter = _PersistentRateLimiter(
            database_path,
            clock=clock,
            sleep=sleep,
        )

    def get_train(
        self,
        number: str,
        *,
        use_cache: bool = True,
        automatic: bool = False,
    ) -> bytes:
        return self._get(
            f"/trains/{quote(number, safe='')}",
            use_cache=use_cache,
            automatic=automatic,
        )

    def get_live_train(
        self,
        number: str,
        *,
        date: str | None = None,
        use_cache: bool = True,
        automatic: bool = False,
    ) -> bytes:
        endpoint = f"/trains/{quote(number, safe='')}/live"
        if date is not None:
            try:
                parsed_date = date_type.fromisoformat(date)
            except ValueError as error:
                raise ValueError("date must use YYYY-MM-DD format.") from error
            if parsed_date.isoformat() != date:
                raise ValueError("date must use YYYY-MM-DD format.")
            endpoint = f"{endpoint}?{urlencode({'date': date})}"
        return self._get(endpoint, use_cache=use_cache, automatic=automatic)

    def get_trains_between(
        self,
        from_station: str,
        to_station: str,
        *,
        use_cache: bool = True,
    ) -> bytes:
        return self._get(
            f"/trains/between/{quote(from_station, safe='')}/{quote(to_station, safe='')}",
            use_cache=use_cache,
        )

    def _get(
        self,
        endpoint: str,
        *,
        use_cache: bool,
        automatic: bool = False,
    ) -> bytes:
        now = self._clock()
        if use_cache:
            with self._cache_lock:
                cached = self._cache.get(endpoint)
                if cached is not None and cached[0] > now:
                    return cached[1]

        for attempt in range(self._max_retries + 1):
            self._rate_limiter.acquire(automatic=automatic)
            request = Request(
                f"{API_BASE_URL}{endpoint}",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Accept": "application/json",
                },
                method="GET",
            )
            try:
                with urlopen(request, timeout=self._timeout_seconds) as response:
                    body = response.read()
            except HTTPError as error:
                if error.code == 429:
                    headers = _safe_rate_limit_headers(error.headers, self._api_key)
                    message = _http_error_message(error, self._api_key)
                    error.close()
                    backoff = self._rate_limiter.record_rate_limit(headers, message)
                    raise RailRadarRateLimitError(endpoint, message, backoff) from None
                if 500 <= error.code < 600:
                    if attempt < self._max_retries:
                        delay = self._retry_delay(attempt, error.headers)
                        error.close()
                        self._sleep(delay)
                        continue
                error.close()
                raise RailRadarHTTPError(error.code, endpoint) from None
            except (URLError, TimeoutError, OSError) as error:
                if attempt < self._max_retries:
                    self._sleep(min(2**attempt, 8))
                    continue
                message = _redact_secret(str(error), self._api_key)
                raise RailRadarNetworkError(endpoint, message) from None

            self._rate_limiter.clear_backoff()
            if use_cache and self._cache_ttl_seconds:
                with self._cache_lock:
                    self._cache[endpoint] = (
                        self._clock() + self._cache_ttl_seconds,
                        body,
                    )
            return body

        raise RuntimeError("RailRadar retry loop ended unexpectedly.")

    def usage_today(self) -> tuple[int, int]:
        return self._rate_limiter.usage_today()

    def backoff_status(self) -> RateLimitBackoff | None:
        return self._rate_limiter.backoff_status()

    def clear_backoff(self) -> None:
        self._rate_limiter.clear_backoff()

    @staticmethod
    def _retry_delay(attempt: int, headers: Message | None) -> float:
        retry_after = headers.get("Retry-After") if headers is not None else None
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_time = parsedate_to_datetime(retry_after)
                    if retry_time.tzinfo is None:
                        retry_time = retry_time.replace(tzinfo=timezone.utc)
                    return max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(2**attempt, 8)


def _safe_rate_limit_headers(
    headers: Message | None,
    api_key: str,
) -> dict[str, str]:
    if headers is None:
        return {}
    return {
        name: _redact_secret(value.strip(), api_key)[:200]
        for name in RATE_LIMIT_HEADERS
        if (value := headers.get(name)) is not None
    }


def _http_error_message(error: HTTPError, api_key: str) -> str:
    fallback = str(error.reason) if error.reason else "HTTP 429"
    try:
        body = error.read(4096)
        payload = json.loads(body)
        error_data = payload.get("error") if isinstance(payload, dict) else None
        message = error_data.get("message") if isinstance(error_data, dict) else None
        if not isinstance(message, str):
            message = fallback
    except (AttributeError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        message = fallback
    return _redact_secret(message, api_key)[:500]


def _redact_secret(value: str, api_key: str) -> str:
    value = value.replace(api_key, "[REDACTED]") if api_key else value
    return re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", value)


def _header_integer(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_retry_after(value: str | None, now: float) -> float | None:
    if value is None:
        return None
    try:
        return now + max(0.0, float(value))
    except ValueError:
        retry_time = _parse_http_date(value)
        return max(now, retry_time.timestamp()) if retry_time else None


def _parse_http_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def clear_persistent_rate_limit_backoff(
    usage_database: Path | None = None,
) -> None:
    database_path = usage_database or PROJECT_ROOT / ".railradar_usage.sqlite3"
    _PersistentRateLimiter(database_path).clear_backoff()
