from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .collector import plan_due_runs
from .database import DATABASE_PATH, PROJECT_ROOT
from .database_backup import (
    AUTOMATIC_BACKUP_DIRECTORY,
    verify_backup_integrity,
)
from .railradar import AUTOMATIC_DAILY_REQUEST_LIMIT, DAILY_REQUEST_LIMIT

IST = ZoneInfo("Asia/Kolkata")
LOG_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) ERROR "
)
REQUEST_DATABASE_PATH = PROJECT_ROOT / ".railradar_usage.sqlite3"
LOG_PATH = PROJECT_ROOT / "logs" / "collector.log"
TRAIN_LIST_PATH = PROJECT_ROOT / "trains.json"
TRAIN_CATALOG_PATH = PROJECT_ROOT / "train_catalog.json"


def build_health_report(
    *,
    database_path: Path = DATABASE_PATH,
    request_database_path: Path = REQUEST_DATABASE_PATH,
    log_path: Path = LOG_PATH,
    backup_directory: Path = AUTOMATIC_BACKUP_DIRECTORY,
    train_list_path: Path = TRAIN_LIST_PATH,
    catalog_path: Path = TRAIN_CATALOG_PATH,
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_at = now or datetime.now(IST)
    if checked_at.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    checked_at = checked_at.astimezone(IST)
    checked_at_utc = checked_at.astimezone(timezone.utc)
    cutoff_24h = checked_at_utc - timedelta(hours=24)
    cutoff_12h = checked_at_utc - timedelta(hours=12)
    cutoff_36h = checked_at_utc - timedelta(hours=36)
    reasons: list[str] = []

    request_count, automatic_count = _request_usage(
        request_database_path,
        checked_at.date().isoformat(),
    )
    errors_last_24h = _count_recent_errors(log_path, checked_at_utc)
    if errors_last_24h:
        reasons.append(
            f"{errors_last_24h} collector error(s) were logged in the last 24 hours."
        )

    tracked_pairs, catalog_data = _load_tracked_pairs(train_list_path, catalog_path)
    if catalog_data is None:
        reasons.append("Tracked train catalog is unavailable; pair coverage may be incomplete.")

    last_train_fetch: datetime | None = None
    recent_successful_runs: set[tuple[str, str]] = set()
    last_weather_fetch: datetime | None = None
    observed_days: Counter[tuple[str, str]] = Counter()
    run_states: dict[tuple[str, str], dict[str, Any]] = {}
    if database_path.is_file():
        with closing(_connect_readonly(database_path)) as connection:
            tables = _table_names(connection)
            if "raw_live_responses" in tables:
                for row in connection.execute(
                    "SELECT train_number, start_date, fetched_at FROM raw_live_responses"
                ):
                    fetched_at = _parse_timestamp(row["fetched_at"])
                    if last_train_fetch is None or fetched_at > last_train_fetch:
                        last_train_fetch = fetched_at
                    if fetched_at >= cutoff_24h:
                        recent_successful_runs.add(
                            (str(row["train_number"]), str(row["start_date"]))
                        )

            if "weather_collection_state" in tables:
                row = connection.execute(
                    "SELECT last_success_at FROM weather_collection_state WHERE id = 1"
                ).fetchone()
                if row is not None and row["last_success_at"]:
                    last_weather_fetch = _parse_timestamp(row["last_success_at"])
            elif "weather_forecasts" in tables:
                row = connection.execute(
                    "SELECT MAX(fetched_at) AS fetched_at FROM weather_forecasts"
                ).fetchone()
                if row is not None and row["fetched_at"]:
                    last_weather_fetch = _parse_timestamp(row["fetched_at"])

            if "train_snapshots" in tables:
                for row in connection.execute(
                    """SELECT train_number, station_code,
                              COUNT(DISTINCT start_date) AS observed_days
                       FROM train_snapshots
                       WHERE provenance = 'observed'
                         AND (actual_arrival IS NOT NULL OR actual_departure IS NOT NULL)
                       GROUP BY train_number, station_code"""
                ):
                    observed_days[(row["train_number"], row["station_code"])] = int(
                        row["observed_days"]
                    )

            if "train_run_states" in tables:
                columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(train_run_states)")
                }
                fields = (
                    "status",
                    "last_success_at",
                    "last_attempt_at",
                    "next_poll_at",
                    "attempt_count",
                    "reported_delay_minutes",
                )
                selected = [
                    name if name in columns else _run_state_default(name)
                    for name in fields
                ]
                for row in connection.execute(
                    "SELECT train_number, start_date, " + ", ".join(selected)
                    + " FROM train_run_states"
                ):
                    run_states[(row["train_number"], row["start_date"])] = {
                        field: row[index + 2] for index, field in enumerate(fields)
                    }
    else:
        reasons.append("Fog Mode database is unavailable.")

    due_runs: list[Any] = []
    if catalog_data is not None:
        trains, catalog = catalog_data
        try:
            due_runs = plan_due_runs(catalog, trains, run_states, checked_at)
        except (KeyError, TypeError, ValueError) as error:
            reasons.append(f"Could not evaluate due runs: {error}")
    if due_runs and not any(
        (run.train_number, run.start_date) in recent_successful_runs
        for run in due_runs
    ):
        reasons.append(
            f"{len(due_runs)} run(s) are due, but none had a successful train fetch "
            "in the last 24 hours."
        )

    if last_weather_fetch is None:
        reasons.append("No successful weather fetch is recorded.")
    elif last_weather_fetch < cutoff_12h:
        reasons.append("The latest successful weather fetch is older than 12 hours.")

    latest_backup = _latest_backup(backup_directory)
    if latest_backup is None:
        reasons.append("No automatic database backup is available.")
    else:
        backup_path, backup_time, integrity_ok = latest_backup
        if not integrity_ok:
            reasons.append("The latest automatic database backup failed its integrity check.")
        if backup_time < cutoff_36h:
            reasons.append("The latest automatic database backup is older than 36 hours.")

    pair_counts = Counter(
        _observed_day_bucket(observed_days.get(pair, 0))
        for pair in tracked_pairs | set(observed_days)
    )
    bins = {
        "0": pair_counts["0"],
        "1-4": pair_counts["1-4"],
        "5-13": pair_counts["5-13"],
        "14+": pair_counts["14+"],
    }

    return {
        "checked_at": checked_at.isoformat(),
        "status": "WARNING" if reasons else "OK",
        "reasons": reasons or ["No health warnings."],
        "last_successful_train_fetch": _as_ist(last_train_fetch),
        "last_successful_weather_fetch": _as_ist(last_weather_fetch),
        "requests_used_today": {
            "total": request_count,
            "daily_limit": DAILY_REQUEST_LIMIT,
            "automatic": automatic_count,
            "automatic_daily_limit": AUTOMATIC_DAILY_REQUEST_LIMIT,
        },
        "errors_last_24h": errors_last_24h,
        "due_runs_now": len(due_runs),
        "latest_backup": (
            {
                "path": str(backup_path),
                "created_at": _as_ist(backup_time),
                "integrity": "ok" if integrity_ok else "failed",
            }
            if latest_backup is not None
            else None
        ),
        "observed_days_per_train_station_pair": bins,
    }


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def _request_usage(path: Path, day: str) -> tuple[int, int]:
    if not path.is_file():
        return 0, 0
    with closing(_connect_readonly(path)) as connection:
        tables = _table_names(connection)
        if "railradar_daily_counts" not in tables:
            return 0, 0
        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(railradar_daily_counts)"
            )
        }
        automatic_column = "automatic_count" if "automatic_count" in columns else "0"
        row = connection.execute(
            f"""SELECT request_count, {automatic_column}
                FROM railradar_daily_counts WHERE day = ?""",
            (day,),
        ).fetchone()
    return (int(row[0]), int(row[1])) if row is not None else (0, 0)


def _count_recent_errors(path: Path, now_utc: datetime) -> int:
    if not path.is_file():
        return 0
    cutoff = now_utc - timedelta(hours=24)
    errors = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_TIMESTAMP.match(line)
        if match is None:
            continue
        logged_at = datetime.strptime(
            match.group(1),
            "%Y-%m-%d %H:%M:%S,%f",
        ).replace(tzinfo=IST)
        if cutoff <= logged_at.astimezone(timezone.utc) <= now_utc:
            errors += 1
    return errors


def _load_tracked_pairs(
    train_list_path: Path,
    catalog_path: Path,
) -> tuple[set[tuple[str, str]], tuple[list[str], dict[str, dict[str, Any]]] | None]:
    try:
        train_numbers = json.loads(train_list_path.read_text(encoding="utf-8"))
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set(), None
    if (
        not isinstance(train_numbers, list)
        or not all(isinstance(number, str) for number in train_numbers)
        or not isinstance(catalog, dict)
    ):
        return set(), None

    pairs: set[tuple[str, str]] = set()
    for train_number in train_numbers:
        train = catalog.get(train_number)
        if not isinstance(train, dict) or not isinstance(train.get("schedule"), list):
            continue
        for stop in train["schedule"]:
            if (
                isinstance(stop, dict)
                and stop.get("isHalt") is True
                and isinstance(stop.get("stationCode"), str)
            ):
                pairs.add((train_number, stop["stationCode"]))
    typed_catalog = {
        number: train
        for number, train in catalog.items()
        if isinstance(number, str) and isinstance(train, dict)
    }
    return pairs, (train_numbers, typed_catalog)


def _latest_backup(
    backup_directory: Path,
) -> tuple[Path, datetime, bool] | None:
    if not backup_directory.is_dir():
        return None
    candidates = [
        path
        for path in backup_directory.iterdir()
        if path.is_file() and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.sqlite3", path.name)
    ]
    if not candidates:
        return None
    path = max(candidates, key=lambda item: item.stat().st_mtime)
    backup_time = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return path, backup_time, verify_backup_integrity(path)


def _observed_day_bucket(days: int) -> str:
    if days == 0:
        return "0"
    if days < 5:
        return "1-4"
    if days < 14:
        return "5-13"
    return "14+"


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(timezone.utc)


def _as_ist(value: datetime | None) -> str | None:
    return value.astimezone(IST).isoformat() if value is not None else None


def _run_state_default(name: str) -> str:
    if name == "attempt_count":
        return "0 AS attempt_count"
    return f"NULL AS {name}"
