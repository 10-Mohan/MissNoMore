from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .database import DATABASE_PATH, PROJECT_ROOT
from .database_backup import DatabaseBackupError, backup_database_to_path

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_INTERVAL = timedelta(hours=6)
WEATHER_RETRY_BASE = timedelta(minutes=30)
WEATHER_RETRY_MAX = timedelta(hours=6)
FORECAST_HOURS = 72
IST = ZoneInfo("Asia/Kolkata")
HOURLY_VARIABLES = (
    "visibility",
    "relative_humidity_2m",
    "temperature_2m",
    "dew_point_2m",
    "wind_speed_10m",
)
WEATHER_SCHEMA = """
CREATE TABLE IF NOT EXISTS weather_forecasts (
    id INTEGER PRIMARY KEY,
    station_code TEXT NOT NULL,
    forecast_target_time TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    model_run_time TEXT,
    visibility REAL,
    relative_humidity_2m REAL,
    temperature_2m REAL,
    dew_point_2m REAL,
    wind_speed_10m REAL,
    UNIQUE (station_code, forecast_target_time, fetched_at)
);
CREATE INDEX IF NOT EXISTS idx_weather_forecast_lookup
    ON weather_forecasts (station_code, forecast_target_time, fetched_at);
CREATE TABLE IF NOT EXISTS weather_collection_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_attempted_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT
);
INSERT OR IGNORE INTO weather_collection_state (id) VALUES (1);
"""

TRAIN_LIST_PATH = PROJECT_ROOT / "trains.json"
TRAIN_CATALOG_PATH = PROJECT_ROOT / "train_catalog.json"
STATIONS_PATH = PROJECT_ROOT / "stations.json"
DEFAULT_LOCK_PATH = PROJECT_ROOT / "logs" / "collector.lock"


class WeatherCollectionError(RuntimeError):
    pass


@dataclass(frozen=True)
class WeatherStation:
    code: str
    latitude: float
    longitude: float


@dataclass(frozen=True)
class WeatherCollectionResult:
    station_count: int
    rows_stored: int
    requests_made: int
    fetched_at: str
    backup_path: Path | None


WeatherFetcher = Callable[[Sequence[WeatherStation]], bytes]


def load_halt_stations(
    train_list_path: Path = TRAIN_LIST_PATH,
    catalog_path: Path = TRAIN_CATALOG_PATH,
    stations_path: Path = STATIONS_PATH,
) -> list[WeatherStation]:
    try:
        train_numbers = json.loads(train_list_path.read_text(encoding="utf-8"))
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        station_records = json.loads(stations_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise WeatherCollectionError(f"Could not read cached station data: {error}") from error

    if not isinstance(train_numbers, list) or not all(
        isinstance(number, str) for number in train_numbers
    ):
        raise WeatherCollectionError("trains.json must contain a list of train numbers.")
    if not isinstance(catalog, dict) or not isinstance(station_records, list):
        raise WeatherCollectionError("Train catalog or station catalog has an invalid shape.")

    halt_codes: set[str] = set()
    for train_number in train_numbers:
        train = catalog.get(train_number)
        if not isinstance(train, dict) or not isinstance(train.get("schedule"), list):
            raise WeatherCollectionError(
                f"No cached schedule is available for train {train_number}."
            )
        for stop in train["schedule"]:
            if (
                isinstance(stop, dict)
                and stop.get("isHalt") is True
                and isinstance(stop.get("stationCode"), str)
            ):
                halt_codes.add(stop["stationCode"])

    coordinates: dict[str, WeatherStation] = {}
    for station in station_records:
        if not isinstance(station, dict) or not isinstance(station.get("code"), str):
            continue
        code = station["code"]
        if code not in halt_codes:
            continue
        latitude = station.get("lat")
        longitude = station.get("lng")
        if (
            isinstance(latitude, bool)
            or not isinstance(latitude, (int, float))
            or isinstance(longitude, bool)
            or not isinstance(longitude, (int, float))
        ):
            raise WeatherCollectionError(f"Station {code} has invalid coordinates.")
        coordinates[code] = WeatherStation(code, float(latitude), float(longitude))

    missing = sorted(halt_codes - coordinates.keys())
    if missing:
        raise WeatherCollectionError(
            "Missing coordinates for halt station(s): " + ", ".join(missing)
        )
    return [coordinates[code] for code in sorted(halt_codes)]


def ensure_weather_schema_locked(database_path: Path = DATABASE_PATH) -> Path | None:
    """Create the weather tables; caller must hold the shared collector lock."""
    if not database_path.is_file():
        raise FileNotFoundError(f"Database does not exist: {database_path}")

    with closing(sqlite3.connect(database_path)) as connection:
        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        state_columns = (
            {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(weather_collection_state)"
                )
            }
            if "weather_collection_state" in existing
            else set()
        )
    missing_state_columns = (
        {"consecutive_failures", "next_attempt_at"} - state_columns
        if "weather_collection_state" in existing
        else set()
    )
    missing_tables = not {
        "weather_forecasts",
        "weather_collection_state",
    } <= existing
    if not missing_tables and not missing_state_columns:
        return None

    backup_path = _weather_backup_path(database_path)
    backup_database_to_path(database_path, backup_path)

    with closing(sqlite3.connect(database_path)) as connection:
        try:
            connection.executescript("BEGIN IMMEDIATE;\n" + WEATHER_SCHEMA)
            for column, definition in (
                ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
                ("next_attempt_at", "TEXT"),
            ):
                if column in missing_state_columns:
                    connection.execute(
                        f"ALTER TABLE weather_collection_state "
                        f"ADD COLUMN {column} {definition}"
                    )
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
    return backup_path


def collect_weather_locked(
    *,
    database_path: Path = DATABASE_PATH,
    train_list_path: Path = TRAIN_LIST_PATH,
    catalog_path: Path = TRAIN_CATALOG_PATH,
    stations_path: Path = STATIONS_PATH,
    now: datetime | None = None,
    force: bool = False,
    fetcher: WeatherFetcher | None = None,
) -> WeatherCollectionResult | None:
    """Collect one batch while the caller holds the shared collector lock."""
    backup_path = ensure_weather_schema_locked(database_path)
    attempted_at = _utc_now(now)
    if not _claim_weather_attempt(database_path, attempted_at, force):
        return None

    try:
        stations = load_halt_stations(
            train_list_path=train_list_path,
            catalog_path=catalog_path,
            stations_path=stations_path,
        )
        if not stations:
            raise WeatherCollectionError("No halt stations with coordinates were found.")
        request = fetcher or fetch_open_meteo
        response_body = request(stations)
        fetched_at = _utc_now(now)
        rows = parse_weather_response(response_body, stations, fetched_at)
        stored = _store_forecasts(database_path, rows, fetched_at)
    except (
        DatabaseBackupError,
        OSError,
        ValueError,
        sqlite3.Error,
        WeatherCollectionError,
    ) as error:
        _record_weather_error(database_path, str(error), attempted_at)
        raise

    return WeatherCollectionResult(
        station_count=len(stations),
        rows_stored=stored,
        requests_made=1,
        fetched_at=fetched_at,
        backup_path=backup_path,
    )


def collect_weather_after_train(logger: logging.Logger) -> None:
    try:
        result = collect_weather_locked()
        if result is not None:
            logger.info(
                "Weather collected stations=%d rows=%d requests=%d",
                result.station_count,
                result.rows_stored,
                result.requests_made,
            )
    except (
        DatabaseBackupError,
        OSError,
        ValueError,
        sqlite3.Error,
        WeatherCollectionError,
    ) as error:
        logger.error(
            "Weather collection failed; train collection is unaffected: %s",
            error,
        )


def fetch_open_meteo(stations: Sequence[WeatherStation]) -> bytes:
    query = urlencode(
        {
            "latitude": ",".join(str(station.latitude) for station in stations),
            "longitude": ",".join(str(station.longitude) for station in stations),
            "hourly": ",".join(HOURLY_VARIABLES),
            "forecast_hours": str(FORECAST_HOURS),
            "timezone": "Asia/Kolkata",
        }
    )
    request = Request(f"{OPEN_METEO_URL}?{query}", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=30) as response:
            return response.read()
    except OSError as error:
        raise WeatherCollectionError(f"Open-Meteo request failed: {error}") from error


def parse_weather_response(
    response_body: bytes,
    stations: Sequence[WeatherStation],
    fetched_at: str,
) -> list[dict[str, Any]]:
    try:
        payload = json.loads(response_body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WeatherCollectionError("Open-Meteo returned invalid JSON.") from error

    if isinstance(payload, dict) and payload.get("error"):
        reason = payload.get("reason", "unspecified API error")
        raise WeatherCollectionError(f"Open-Meteo error: {reason}")
    if isinstance(payload, list):
        locations = payload
    elif len(stations) == 1 and isinstance(payload, dict):
        locations = [payload]
    else:
        raise WeatherCollectionError("Open-Meteo returned an unexpected batch response shape.")
    if len(locations) != len(stations):
        raise WeatherCollectionError(
            f"Open-Meteo returned {len(locations)} location(s) for "
            f"{len(stations)} requested station(s)."
        )

    rows: list[dict[str, Any]] = []
    for station, location in zip(stations, locations):
        if not isinstance(location, dict) or not isinstance(location.get("hourly"), dict):
            raise WeatherCollectionError(
                f"Open-Meteo response for station {station.code} has no hourly data."
            )
        if location.get("timezone") not in (None, "Asia/Kolkata"):
            raise WeatherCollectionError(
                f"Open-Meteo returned an unexpected timezone for {station.code}."
            )
        hourly = location["hourly"]
        times = hourly.get("time")
        if not isinstance(times, list):
            raise WeatherCollectionError(
                f"Open-Meteo response for station {station.code} has no hourly times."
            )
        values_by_variable: dict[str, list[Any]] = {}
        for variable in HOURLY_VARIABLES:
            values = hourly.get(variable)
            if values is None:
                values_by_variable[variable] = [None] * len(times)
            elif not isinstance(values, list) or len(values) != len(times):
                raise WeatherCollectionError(
                    f"Open-Meteo returned misaligned {variable} values for {station.code}."
                )
            else:
                values_by_variable[variable] = values

        for index, forecast_time in enumerate(times):
            target_time = _forecast_time(forecast_time)
            row: dict[str, Any] = {
                "station_code": station.code,
                "forecast_target_time": target_time,
                "fetched_at": fetched_at,
                "model_run_time": None,
            }
            for variable in HOURLY_VARIABLES:
                row[variable] = _nullable_number(
                    values_by_variable[variable][index], variable, station.code
                )
            rows.append(row)
    return rows


def join_arrival_with_forecast(
    connection: sqlite3.Connection,
    arrival_event: Mapping[str, Any],
    prediction_time: datetime,
) -> dict[str, Any] | None:
    """Return the latest forecast for this arrival fetched strictly before prediction."""
    if arrival_event.get("event_type") != "arrival":
        raise ValueError("Weather features can only be joined to arrival events.")
    station_code = arrival_event.get("station_code")
    scheduled_time = arrival_event.get("scheduled_time")
    if not isinstance(station_code, str) or not isinstance(scheduled_time, str):
        raise ValueError("Arrival event must include station_code and scheduled_time.")
    weather = latest_forecast_for_event(
        connection,
        station_code,
        scheduled_time,
        prediction_time,
    )
    if weather is None:
        return None
    return {"arrival": dict(arrival_event), "weather": weather}


def latest_forecast_for_event(
    connection: sqlite3.Connection,
    station_code: str,
    scheduled_time: str,
    prediction_time: datetime,
) -> dict[str, Any] | None:
    if prediction_time.tzinfo is None:
        raise ValueError("prediction_time must include a timezone.")
    event_time = _parse_aware_time(scheduled_time, "scheduled_time").astimezone(IST)
    target_time = event_time.replace(minute=0, second=0, microsecond=0).isoformat()
    prediction_utc = prediction_time.astimezone(timezone.utc).isoformat()
    has_weather_table = connection.execute(
        """SELECT 1 FROM sqlite_master
           WHERE type = 'table' AND name = 'weather_forecasts'"""
    ).fetchone()
    if has_weather_table is None:
        return None
    cursor = connection.execute(
        """SELECT station_code, forecast_target_time, fetched_at, model_run_time,
                  visibility, relative_humidity_2m, temperature_2m,
                  dew_point_2m, wind_speed_10m
           FROM weather_forecasts
           WHERE station_code = ? AND forecast_target_time = ? AND fetched_at < ?
           ORDER BY fetched_at DESC
           LIMIT 1""",
        (station_code, target_time, prediction_utc),
    )
    weather_row = cursor.fetchone()
    if weather_row is None:
        return None
    if isinstance(weather_row, sqlite3.Row):
        return dict(weather_row)
    return dict(zip((column[0] for column in cursor.description), weather_row))


def _claim_weather_attempt(
    database_path: Path,
    attempted_at: str,
    force: bool,
) -> bool:
    with closing(sqlite3.connect(database_path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        state = connection.execute(
            """SELECT last_attempted_at, last_success_at, last_error,
                      consecutive_failures, next_attempt_at
               FROM weather_collection_state WHERE id = 1"""
        ).fetchone()
        if state is None:
            raise WeatherCollectionError("Weather collection state is not initialized.")
        if not force:
            current = _parse_aware_time(attempted_at, "attempted_at")
            next_attempt_at = state["next_attempt_at"]
            if next_attempt_at:
                next_attempt = _parse_aware_time(next_attempt_at, "next_attempt_at")
            elif state["last_attempted_at"]:
                previous = _parse_aware_time(
                    state["last_attempted_at"],
                    "last_attempted_at",
                )
                interval = (
                    WEATHER_RETRY_BASE
                    if state["last_error"]
                    else WEATHER_INTERVAL
                )
                next_attempt = previous + interval
            else:
                next_attempt = None
            if next_attempt is not None and current < next_attempt:
                connection.rollback()
                return False
        connection.execute(
            """UPDATE weather_collection_state
               SET last_attempted_at = ?, last_error = NULL WHERE id = 1""",
            (attempted_at,),
        )
        connection.commit()
    return True


def _store_forecasts(
    database_path: Path,
    rows: Sequence[Mapping[str, Any]],
    fetched_at: str,
) -> int:
    with closing(sqlite3.connect(database_path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            before = connection.total_changes
            connection.executemany(
                """INSERT OR IGNORE INTO weather_forecasts
                   (station_code, forecast_target_time, fetched_at, model_run_time,
                    visibility, relative_humidity_2m, temperature_2m,
                    dew_point_2m, wind_speed_10m)
                   VALUES (:station_code, :forecast_target_time, :fetched_at,
                           :model_run_time, :visibility, :relative_humidity_2m,
                           :temperature_2m, :dew_point_2m, :wind_speed_10m)""",
                rows,
            )
            stored = connection.total_changes - before
            connection.execute(
                """UPDATE weather_collection_state
                   SET last_success_at = ?, last_error = NULL,
                       consecutive_failures = 0, next_attempt_at = ?
                   WHERE id = 1""",
                (
                    fetched_at,
                    (
                        datetime.fromisoformat(fetched_at) + WEATHER_INTERVAL
                    ).isoformat(),
                ),
            )
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
    return stored


def _record_weather_error(
    database_path: Path,
    error_message: str,
    attempted_at: str,
) -> None:
    with closing(sqlite3.connect(database_path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        state = connection.execute(
            "SELECT consecutive_failures FROM weather_collection_state WHERE id = 1"
        ).fetchone()
        failure_count = (state["consecutive_failures"] if state else 0) + 1
        retry_seconds = min(
            WEATHER_RETRY_BASE.total_seconds() * 2 ** (failure_count - 1),
            WEATHER_RETRY_MAX.total_seconds(),
        )
        next_attempt = (
            _parse_aware_time(attempted_at, "attempted_at")
            + timedelta(seconds=retry_seconds)
        ).isoformat()
        connection.execute(
            """UPDATE weather_collection_state SET
               last_error = ?, consecutive_failures = ?, next_attempt_at = ?
               WHERE id = 1""",
            (error_message, failure_count, next_attempt),
        )
        connection.commit()


def _weather_backup_path(database_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return database_path.with_name(
        f"{database_path.stem}.before_weather_schema_{stamp}.db"
    )


def _forecast_time(value: Any) -> str:
    if not isinstance(value, str):
        raise WeatherCollectionError("Open-Meteo returned a non-string forecast time.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise WeatherCollectionError(
            f"Open-Meteo returned an invalid forecast time: {value}"
        ) from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    else:
        parsed = parsed.astimezone(IST)
    return parsed.isoformat()


def _nullable_number(value: Any, variable: str, station_code: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WeatherCollectionError(
            f"Open-Meteo returned an invalid {variable} value for {station_code}."
        )
    return float(value)


def _parse_aware_time(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO-8601 datetime.") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone.")
    return parsed


def _utc_now(value: datetime | None) -> str:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("Weather collection clock must return a timezone-aware datetime.")
    return current.astimezone(timezone.utc).isoformat()
