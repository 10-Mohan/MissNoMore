import sqlite3
import time
from contextlib import closing
from datetime import date as date_type
from datetime import datetime, timezone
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
                if error.code == 429 or 500 <= error.code < 600:
                    if attempt < self._max_retries:
                        delay = self._retry_delay(attempt, error.headers)
                        error.close()
                        self._sleep(delay)
                        continue
                error.close()
                raise RailRadarHTTPError(error.code, endpoint) from None
            except (URLError, TimeoutError, OSError):
                if attempt < self._max_retries:
                    self._sleep(min(2**attempt, 8))
                    continue
                raise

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
