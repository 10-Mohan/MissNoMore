import json
import math
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, inspect, or_, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .database import Base, engine
from .models import RawLiveResponse, TrainRunState, TrainSnapshot
from .railradar import (
    AUTOMATIC_DAILY_REQUEST_LIMIT,
    DAILY_REQUEST_LIMIT,
    PROJECT_ROOT,
    RailRadarClient,
)
from .training_data import OBSERVED_TRAINING_VIEW_SQL

SAMPLES_DIR = PROJECT_ROOT / "samples"
TRAIN_LIST_PATH = PROJECT_ROOT / "trains.json"
STATIONS_CACHE_PATH = PROJECT_ROOT / "stations.json"
TRAIN_CATALOG_PATH = PROJECT_ROOT / "train_catalog.json"
IST = ZoneInfo("Asia/Kolkata")
POLL_INTERVAL = timedelta(minutes=15)
MAX_RUN_AGE = timedelta(days=7)
MAX_DELAY_AFTER_ARRIVAL = timedelta(hours=6)
MAX_REPORTED_DELAY_BUFFER = timedelta(minutes=30)
FIRST_POLL_AFTER_DEPARTURE = timedelta(hours=1)
FINAL_POLL_AFTER_ARRIVAL = timedelta(minutes=30)
FINAL_RETRY_INTERVAL = timedelta(hours=2)
MINIMUM_ENROUTE_INTERVAL = timedelta(hours=3)
MAX_RUN_REQUESTS = 8
MAX_ENROUTE_REQUESTS = MAX_RUN_REQUESTS - 2
MAX_RUNS_PER_WAKE = 5
AUTOMATIC_DAILY_PACING_TARGET = 200

SNAPSHOT_VALUE_COLUMNS = (
    "scheduled_arrival",
    "actual_arrival",
    "arrival_delay",
    "predicted_arrival",
    "predicted_arrival_delay",
    "scheduled_departure",
    "actual_departure",
    "departure_delay",
    "predicted_departure",
    "predicted_departure_delay",
    "station_code",
    "provenance",
    "station_status",
    "run_status",
    "last_updated_at",
    "predicted_last_updated_at",
    "predicted_fetched_at",
)


def load_train_numbers(path: Path = TRAIN_LIST_PATH) -> list[str]:
    train_numbers = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(train_numbers, list) or not all(
        isinstance(number, str) and number for number in train_numbers
    ):
        raise ValueError(f"{path} must contain a JSON array of train-number strings.")
    return train_numbers


def parse_live_response(
    train_number: str,
    response_body: bytes,
    fetched_at: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    envelope = json.loads(response_body)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict):
        raise ValueError("RailRadar live response is missing its data object.")
    if str(data.get("trainNumber")) != train_number:
        raise ValueError(f"Live response train number does not match {train_number}.")

    start_date = data.get("startDate")
    run_status = data.get("status")
    route = data.get("route")
    if not isinstance(start_date, str) or not isinstance(run_status, str):
        raise ValueError("Live response must include startDate and status.")
    if not isinstance(route, list):
        raise ValueError("Live response is missing its route array.")

    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    fetched_time = datetime.fromisoformat(fetched_at)
    snapshots: list[dict[str, Any]] = []
    for stop in route:
        if not isinstance(stop, dict) or stop.get("isHalt") is not True:
            continue
        provenance = stop.get("provenance")
        station_status = stop.get("status")
        raw_arrival = stop.get("actualArrival")
        raw_departure = stop.get("actualDeparture")
        arrival_is_observed = (
            provenance == "observed"
            and station_status in {"departed", "at-station"}
            and _event_time_not_after_fetch(raw_arrival, fetched_time)
        )
        departure_is_observed = (
            provenance == "observed"
            and station_status == "departed"
            and _event_time_not_after_fetch(raw_departure, fetched_time)
        )
        prediction = provenance == "predicted"
        predicted_arrival = (
            raw_arrival if prediction and isinstance(raw_arrival, str) else None
        )
        predicted_departure = (
            raw_departure if prediction and isinstance(raw_departure, str) else None
        )
        predicted_arrival_delay = (
            stop.get("delayArrival")
            if prediction and type(stop.get("delayArrival")) is int
            else None
        )
        predicted_departure_delay = (
            stop.get("delayDeparture")
            if prediction and type(stop.get("delayDeparture")) is int
            else None
        )
        has_prediction = any(
            value is not None
            for value in (
                predicted_arrival,
                predicted_arrival_delay,
                predicted_departure,
                predicted_departure_delay,
            )
        )
        snapshots.append(
            {
                "train_number": train_number,
                "start_date": start_date,
                "station_code": stop["stationCode"],
                "sequence": stop["sequence"],
                "scheduled_arrival": stop.get("scheduledArrival"),
                "actual_arrival": raw_arrival if arrival_is_observed else None,
                "arrival_delay": (
                    stop.get("delayArrival")
                    if arrival_is_observed and type(stop.get("delayArrival")) is int
                    else None
                ),
                "predicted_arrival": predicted_arrival,
                "predicted_arrival_delay": predicted_arrival_delay,
                "scheduled_departure": stop.get("scheduledDeparture"),
                "actual_departure": raw_departure if departure_is_observed else None,
                "departure_delay": (
                    stop.get("delayDeparture")
                    if departure_is_observed and type(stop.get("delayDeparture")) is int
                    else None
                ),
                "predicted_departure": predicted_departure,
                "predicted_departure_delay": predicted_departure_delay,
                "provenance": provenance,
                "station_status": station_status,
                "run_status": run_status,
                "last_updated_at": data.get("lastUpdatedAt"),
                "fetched_at": fetched_at,
                "predicted_last_updated_at": (
                    data.get("lastUpdatedAt") if has_prediction else None
                ),
                "predicted_fetched_at": fetched_at if has_prediction else None,
            }
        )
    return data, snapshots


def _event_time_not_after_fetch(value: Any, fetched_at: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        event_time = datetime.fromisoformat(value)
    except ValueError:
        return False
    if event_time.tzinfo is None or fetched_at.tzinfo is None:
        return False
    return event_time <= fetched_at


def persist_live_response(
    session: Session,
    train_number: str,
    response_body: bytes,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    saved_at = fetched_at or datetime.now(timezone.utc).isoformat()
    data, snapshots = parse_live_response(train_number, response_body, saved_at)

    try:
        session.add(
            RawLiveResponse(
                train_number=train_number,
                start_date=data["startDate"],
                fetched_at=saved_at,
                response_body=response_body,
            )
        )
        if snapshots:
            statement = sqlite_insert(TrainSnapshot).values(snapshots)
            update_values = {
                column: func.coalesce(
                    getattr(statement.excluded, column),
                    getattr(TrainSnapshot, column),
                )
                for column in SNAPSHOT_VALUE_COLUMNS
            }
            update_values["provenance"] = case(
                (
                    or_(
                        TrainSnapshot.actual_arrival.is_not(None),
                        TrainSnapshot.actual_departure.is_not(None),
                    ),
                    "observed",
                ),
                else_=func.coalesce(
                    statement.excluded.provenance,
                    TrainSnapshot.provenance,
                ),
            )
            update_values["fetched_at"] = statement.excluded.fetched_at
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["train_number", "start_date", "sequence"],
                    set_=update_values,
                )
            )
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        raise

    return data


def _read_stations_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    stations = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(stations, list):
        raise ValueError(f"{path} must contain a JSON array.")
    cached: dict[str, dict[str, Any]] = {}
    for station in stations:
        if not isinstance(station, dict) or not isinstance(station.get("code"), str):
            raise ValueError(f"{path} contains an invalid station record.")
        cached[station["code"]] = {
            "code": station["code"],
            "name": station.get("name"),
            "lat": station.get("lat"),
            "lng": station.get("lng"),
        }
    return cached


def _merge_station_details(
    cached: dict[str, dict[str, Any]],
    response_body: bytes,
) -> dict[str, dict[str, Any]]:
    envelope = json.loads(response_body)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    route = data.get("route") if isinstance(data, dict) else None
    if not isinstance(route, list):
        raise ValueError("Train details response is missing its route array.")

    for stop in route:
        station = stop.get("station") if isinstance(stop, dict) else None
        if not isinstance(station, dict) or not isinstance(station.get("code"), str):
            continue
        code = station["code"]
        previous = cached.get(code, {})
        cached[code] = {
            "code": code,
            "name": station.get("name") or previous.get("name"),
            "lat": station.get("lat")
            if station.get("lat") is not None
            else previous.get("lat"),
            "lng": station.get("lng")
            if station.get("lng") is not None
            else previous.get("lng"),
        }
    return cached


def _write_stations_cache(path: Path, stations: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered_stations = [stations[code] for code in sorted(stations)]
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        suffix=".tmp",
        delete=False,
    ) as temporary_file:
        json.dump(ordered_stations, temporary_file, ensure_ascii=False, indent=2)
        temporary_file.write("\n")
        temporary_path = Path(temporary_file.name)
    os.replace(temporary_path, path)


def _write_json_cache(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        suffix=".tmp",
        delete=False,
    ) as temporary_file:
        json.dump(value, temporary_file, ensure_ascii=False, indent=2)
        temporary_file.write("\n")
        temporary_path = Path(temporary_file.name)
    os.replace(temporary_path, path)


def load_train_catalog(path: Path = TRAIN_CATALOG_PATH) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return value


def cached_train_name(train: Mapping[str, Any], train_number: str) -> str:
    name = train.get("trainName")
    return name.strip() if isinstance(name, str) and name.strip() else train_number


def parse_train_details(train_number: str, response_body: bytes) -> dict[str, Any]:
    envelope = json.loads(response_body)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    train = data.get("train") if isinstance(data, dict) else None
    route = data.get("route") if isinstance(data, dict) else None
    if not isinstance(train, dict) or str(train.get("number")) != train_number:
        raise ValueError(f"Train details response does not match {train_number}.")
    if not isinstance(route, list) or not isinstance(train.get("runDays"), list):
        raise ValueError("Train details response is missing route or runDays.")

    source = train.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("code"), str):
        raise ValueError("Train details response is missing the source station code.")
    name = train.get("name")

    schedule: list[dict[str, Any]] = []
    for stop in route:
        if not isinstance(stop, dict):
            continue
        station = stop.get("station")
        if not isinstance(station, dict):
            continue
        schedule.append(
            {
                "sequence": stop.get("sequence"),
                "stationCode": station.get("code"),
                "stationName": station.get("name"),
                "isHalt": stop.get("isHalt"),
                "arrival": stop.get("arrival"),
                "arrivalDay": stop.get("arrivalDay"),
                "departure": stop.get("departure"),
                "departureDay": stop.get("departureDay"),
            }
        )
    return {
        "trainNumber": train_number,
        "trainName": name.strip() if isinstance(name, str) and name.strip() else None,
        "runDays": [str(day).lower() for day in train["runDays"]],
        "sourceCode": source["code"],
        "schedule": schedule,
    }


def cache_train_details(
    client: RailRadarClient,
    train_number: str,
    *,
    catalog_path: Path = TRAIN_CATALOG_PATH,
    stations_path: Path = STATIONS_CACHE_PATH,
    force: bool = False,
    automatic: bool = False,
) -> bool:
    catalog = load_train_catalog(catalog_path)
    cached_name = catalog.get(train_number, {}).get("trainName")
    if (
        train_number in catalog
        and not force
        and isinstance(cached_name, str)
        and cached_name.strip()
    ):
        return False

    response_body = client.get_train(
        train_number,
        use_cache=True,
        automatic=automatic,
    )
    details = parse_train_details(train_number, response_body)
    stations = _read_stations_cache(stations_path)
    _merge_station_details(stations, response_body)
    catalog[train_number] = details
    _write_json_cache(catalog_path, catalog)
    _write_stations_cache(stations_path, stations)
    return True


def ensure_stations_cache(
    client: RailRadarClient,
    train_number: str,
    live_data: dict[str, Any],
    path: Path = STATIONS_CACHE_PATH,
    *,
    automatic: bool = False,
) -> None:
    route = live_data["route"]
    needed_codes = {
        stop["stationCode"]
        for stop in route
        if isinstance(stop, dict) and isinstance(stop.get("stationCode"), str)
    }
    stations = _read_stations_cache(path)
    if needed_codes.issubset(stations):
        return
    if automatic:
        raise ValueError(
            "Station cache is incomplete; run --refresh-catalog before automatic polling."
        )

    details = client.get_train(train_number)
    stations = _merge_station_details(stations, details)
    missing_codes = needed_codes.difference(stations)
    if missing_codes:
        raise ValueError(
            "Train details response did not contain station codes: "
            + ", ".join(sorted(missing_codes))
        )
    _write_stations_cache(path, stations)


def collect_train(
    client: RailRadarClient,
    session: Session,
    train_number: str,
    run_date: str | None = None,
    stations_path: Path = STATIONS_CACHE_PATH,
    *,
    automatic: bool = False,
) -> dict[str, Any]:
    response_body = client.get_live_train(
        train_number,
        date=run_date,
        use_cache=False,
        automatic=automatic,
    )
    data, _ = parse_live_response(train_number, response_body)
    if run_date is not None and data["startDate"] != run_date:
        raise ValueError(
            f"RailRadar returned startDate={data['startDate']} for requested run {run_date}."
        )
    data = persist_live_response(session, train_number, response_body)
    ensure_stations_cache(
        client,
        train_number,
        data,
        stations_path,
        automatic=automatic,
    )
    return data


@dataclass(frozen=True)
class DueRun:
    train_number: str
    start_date: str
    scheduled_departure: datetime
    scheduled_arrival: datetime
    deadline: datetime
    due_at: datetime
    attempt_count: int
    due: bool
    final_fetch: bool
    late_catchup: bool = False


def _scheduled_datetime(day: str, day_number: int, clock: str) -> datetime:
    start = date.fromisoformat(day)
    parsed_time = time.fromisoformat(clock)
    return datetime.combine(start + timedelta(days=day_number - 1), parsed_time, IST)


def _run_window(
    train: dict[str, Any],
    start_date: str,
) -> tuple[datetime, datetime] | None:
    schedule = train.get("schedule")
    if not isinstance(schedule, list):
        return None
    source_code = train.get("sourceCode")
    source_stop = next(
        (
            stop
            for stop in schedule
            if stop.get("stationCode") == source_code
            and isinstance(stop.get("departure"), str)
        ),
        None,
    )
    if source_stop is None:
        return None

    final_stop = next(
        (
            stop
            for stop in reversed(schedule)
            if isinstance(stop.get("arrival"), str)
            or isinstance(stop.get("departure"), str)
        ),
        None,
    )
    if final_stop is None:
        return None

    departure = _scheduled_datetime(
        start_date,
        int(source_stop.get("departureDay") or 1),
        source_stop["departure"],
    )
    if isinstance(final_stop.get("arrival"), str):
        arrival = _scheduled_datetime(
            start_date,
            int(final_stop.get("arrivalDay") or 1),
            final_stop["arrival"],
        )
    else:
        arrival = _scheduled_datetime(
            start_date,
            int(final_stop.get("departureDay") or 1),
            final_stop["departure"],
        )
    return departure, arrival


def _poll_deadline(
    departure: datetime,
    arrival: datetime,
    reported_delay_minutes: int | None,
) -> datetime:
    reported_delay = max(0, reported_delay_minutes or 0)
    delay_grace = timedelta(minutes=reported_delay) + MAX_REPORTED_DELAY_BUFFER
    return min(
        arrival + max(MAX_DELAY_AFTER_ARRIVAL, delay_grace),
        departure + MAX_RUN_AGE,
    )


def _next_poll_at(
    departure: datetime,
    arrival: datetime,
    attempt_count: int,
    last_attempt_at: datetime | None,
    reported_delay_minutes: int | None,
    now: datetime,
) -> datetime | None:
    if attempt_count >= MAX_RUN_REQUESTS:
        return None

    final_poll_at = arrival + FINAL_POLL_AFTER_ARRIVAL
    deadline = _poll_deadline(departure, arrival, reported_delay_minutes)
    if attempt_count == 0:
        next_poll = departure + FIRST_POLL_AFTER_DEPARTURE
    elif last_attempt_at is None:
        next_poll = now
    elif last_attempt_at < final_poll_at:
        journey_duration = arrival - departure
        interval = max(MINIMUM_ENROUTE_INTERVAL, journey_duration / 5)
        if attempt_count >= MAX_ENROUTE_REQUESTS:
            next_poll = final_poll_at
        else:
            next_poll = min(last_attempt_at + interval, final_poll_at)
    else:
        next_poll = last_attempt_at + FINAL_RETRY_INTERVAL

    return next_poll if next_poll <= deadline else None


def plan_due_runs(
    catalog: dict[str, dict[str, Any]],
    train_numbers: list[str],
    run_states: dict[tuple[str, str], dict[str, Any]],
    now: datetime,
) -> list[DueRun]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    now_ist = now.astimezone(IST)
    first_date = now_ist.date() - MAX_RUN_AGE
    results: list[DueRun] = []
    for train_number in train_numbers:
        train = catalog.get(train_number)
        if train is None:
            continue
        run_days = train.get("runDays")
        if not isinstance(run_days, list):
            continue
        for day_offset in range((now_ist.date() - first_date).days + 1):
            start = first_date + timedelta(days=day_offset)
            if start.strftime("%a").lower() not in run_days:
                continue
            window = _run_window(train, start.isoformat())
            if window is None:
                continue
            departure, arrival = window
            if departure > now_ist:
                continue

            state = run_states.get((train_number, start.isoformat()), {})
            if state.get("status") == "completed":
                continue
            attempt_count = int(state.get("attempt_count") or 0)
            reported_delay = state.get("reported_delay_minutes")
            run_deadline = _poll_deadline(departure, arrival, reported_delay)
            late_catchup = bool(state.get("late_catchup_pending"))
            if attempt_count >= MAX_RUN_REQUESTS:
                continue
            if now_ist > run_deadline and not late_catchup:
                continue
            stored_next_poll = state.get("next_poll_at")
            if late_catchup:
                next_poll = (
                    datetime.fromisoformat(stored_next_poll)
                    if isinstance(stored_next_poll, str)
                    else now_ist
                )
            elif isinstance(stored_next_poll, str):
                next_poll = datetime.fromisoformat(stored_next_poll)
            else:
                last_attempt = state.get("last_attempt_at") or state.get("last_success_at")
                if isinstance(last_attempt, str):
                    last_attempt = datetime.fromisoformat(last_attempt)
                next_poll = _next_poll_at(
                    departure,
                    arrival,
                    attempt_count,
                    last_attempt,
                    reported_delay,
                    now,
                )
            if next_poll is None:
                continue
            due = next_poll <= now
            if not due:
                continue
            results.append(
                DueRun(
                    train_number=train_number,
                    start_date=start.isoformat(),
                    scheduled_departure=departure,
                    scheduled_arrival=arrival,
                    deadline=run_deadline,
                    due_at=next_poll,
                    attempt_count=attempt_count,
                    due=True,
                    final_fetch=late_catchup
                    or next_poll >= arrival + FINAL_POLL_AFTER_ARRIVAL
                    or now_ist >= arrival + FINAL_POLL_AFTER_ARRIVAL,
                    late_catchup=late_catchup,
                )
            )
    return sorted(
        results,
        key=lambda run: (
            not run.final_fetch,
            run.scheduled_arrival,
            run.scheduled_departure,
        ),
    )


def daily_pacing_limit(now: datetime) -> int:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware.")
    now_ist = now.astimezone(IST)
    midnight = datetime.combine(now_ist.date(), time.min, IST)
    elapsed = (now_ist - midnight).total_seconds()
    day_seconds = timedelta(days=1).total_seconds()
    return min(
        AUTOMATIC_DAILY_PACING_TARGET,
        math.ceil(AUTOMATIC_DAILY_PACING_TARGET * elapsed / day_seconds),
    )


def select_due_runs(
    due_runs: list[DueRun],
    now: datetime,
    *,
    automatic_used: int,
    total_used: int,
) -> list[DueRun]:
    available = min(
        MAX_RUNS_PER_WAKE,
        AUTOMATIC_DAILY_REQUEST_LIMIT - automatic_used,
        DAILY_REQUEST_LIMIT - total_used,
        daily_pacing_limit(now) - automatic_used,
    )
    return due_runs[: max(0, available)]


def load_run_states(session: Session) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (state.train_number, state.start_date): {
            "status": state.status,
            "last_success_at": state.last_success_at,
            "last_attempt_at": state.last_attempt_at,
            "next_poll_at": state.next_poll_at,
            "attempt_count": state.attempt_count,
            "reported_delay_minutes": state.reported_delay_minutes,
            "late_catchup_pending": state.late_catchup_pending,
        }
        for state in session.query(TrainRunState).all()
    }


def record_run_success(
    session: Session,
    train_number: str,
    data: dict[str, Any],
    fetched_at: datetime,
    *,
    scheduled_run: DueRun | None = None,
) -> None:
    start_date = data["startDate"]
    fetched_iso = fetched_at.astimezone(timezone.utc).isoformat()
    state = session.get(TrainRunState, (train_number, start_date))
    if state is None:
        state = TrainRunState(train_number=train_number, start_date=start_date)
        state.attempt_count = 1
        session.add(state)
    state.status = data["status"]
    state.last_success_at = fetched_iso
    state.last_error = None
    state.late_catchup_pending = False
    response_delay = data.get("delayMinutes")
    if type(response_delay) is int:
        state.reported_delay_minutes = max(
            state.reported_delay_minutes or 0,
            response_delay,
        )
    if data["status"] == "completed" or scheduled_run is None:
        state.next_poll_at = None
    else:
        next_poll = _next_poll_at(
            scheduled_run.scheduled_departure,
            scheduled_run.scheduled_arrival,
            state.attempt_count,
            datetime.fromisoformat(state.last_attempt_at)
            if state.last_attempt_at
            else fetched_at,
            state.reported_delay_minutes,
            fetched_at,
        )
        state.next_poll_at = next_poll.astimezone(timezone.utc).isoformat() if next_poll else None
    session.commit()


def record_run_attempt(
    session: Session,
    run: DueRun,
    attempted_at: datetime,
) -> int:
    state = session.get(TrainRunState, (run.train_number, run.start_date))
    if state is None:
        state = TrainRunState(
            train_number=run.train_number,
            start_date=run.start_date,
            attempt_count=0,
        )
        session.add(state)
    state.attempt_count += 1
    state.last_attempt_at = attempted_at.astimezone(timezone.utc).isoformat()
    state.next_poll_at = None
    state.last_error = None
    session.commit()
    return state.attempt_count


def record_run_error(
    session: Session,
    train_number: str,
    start_date: str,
    error: str,
    attempted_at: datetime,
    scheduled_run: DueRun,
    *,
    preserve_late_catchup: bool = False,
) -> None:
    state = session.get(TrainRunState, (train_number, start_date))
    if state is None:
        state = TrainRunState(train_number=train_number, start_date=start_date)
        session.add(state)
    state.last_attempt_at = attempted_at.astimezone(timezone.utc).isoformat()
    state.last_error = error
    if state.late_catchup_pending and preserve_late_catchup:
        next_poll = attempted_at + POLL_INTERVAL
    else:
        if state.late_catchup_pending:
            state.late_catchup_pending = False
        next_poll = _next_poll_at(
            scheduled_run.scheduled_departure,
            scheduled_run.scheduled_arrival,
            state.attempt_count,
            attempted_at,
            state.reported_delay_minutes,
            attempted_at,
        )
    state.next_poll_at = next_poll.astimezone(timezone.utc).isoformat() if next_poll else None
    session.commit()


def record_run_network_failure(
    session: Session,
    run: DueRun,
    error: str,
    attempted_at: datetime,
) -> None:
    record_run_deferred(session, run, error, attempted_at)


def record_run_deferred(
    session: Session,
    run: DueRun,
    error: str,
    attempted_at: datetime,
) -> None:
    state = session.get(TrainRunState, (run.train_number, run.start_date))
    if state is None:
        state = TrainRunState(
            train_number=run.train_number,
            start_date=run.start_date,
            attempt_count=0,
        )
        session.add(state)
    state.attempt_count = max(0, state.attempt_count - 1)
    state.last_attempt_at = attempted_at.astimezone(timezone.utc).isoformat()
    state.last_error = error
    state.next_poll_at = (
        attempted_at + POLL_INTERVAL
    ).astimezone(timezone.utc).isoformat()
    session.commit()


def queue_late_catchup(
    session: Session,
    train_number: str,
    start_date: str,
    queued_at: datetime,
) -> None:
    state = session.get(TrainRunState, (train_number, start_date))
    if state is None:
        raise ValueError(f"No run state exists for {train_number} on {start_date}.")
    if state.status == "completed":
        raise ValueError(f"Run {train_number} on {start_date} is already completed.")
    if state.attempt_count >= MAX_RUN_REQUESTS:
        raise ValueError(f"Run {train_number} on {start_date} has exhausted its attempts.")
    state.late_catchup_pending = True
    state.next_poll_at = queued_at.astimezone(timezone.utc).isoformat()
    session.commit()


@contextmanager
def collector_instance_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise RuntimeError("Another collector instance is already running.") from error
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise RuntimeError("Another collector instance is already running.") from error
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def create_tables(target_engine: Engine = engine) -> None:
    Base.metadata.create_all(target_engine)
    run_state_columns = {
        column["name"]
        for column in inspect(target_engine).get_columns("train_run_states")
    }
    snapshot_columns = {
        column["name"]
        for column in inspect(target_engine).get_columns("train_snapshots")
    }
    with target_engine.begin() as connection:
        if "attempt_count" not in run_state_columns:
            connection.execute(
                text(
                    "ALTER TABLE train_run_states "
                    "ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "reported_delay_minutes" not in run_state_columns:
            connection.execute(
                text(
                    "ALTER TABLE train_run_states "
                    "ADD COLUMN reported_delay_minutes INTEGER"
                )
            )
        if "late_catchup_pending" not in run_state_columns:
            connection.execute(
                text(
                    "ALTER TABLE train_run_states "
                    "ADD COLUMN late_catchup_pending BOOLEAN NOT NULL DEFAULT 0"
                )
            )
        snapshot_migrations = {
            "predicted_arrival": "VARCHAR",
            "predicted_arrival_delay": "INTEGER",
            "predicted_departure": "VARCHAR",
            "predicted_departure_delay": "INTEGER",
            "predicted_last_updated_at": "VARCHAR",
            "predicted_fetched_at": "VARCHAR",
        }
        for name, sql_type in snapshot_migrations.items():
            if name not in snapshot_columns:
                connection.execute(
                    text(f"ALTER TABLE train_snapshots ADD COLUMN {name} {sql_type}")
                )
        connection.execute(text(OBSERVED_TRAINING_VIEW_SQL))
