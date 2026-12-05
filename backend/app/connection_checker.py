from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .collector import cached_train_name
from .delay_predictor import (
    MINIMUM_HISTORY_SAMPLES,
    DelayEstimate,
    predict_delay,
)
from .weather import latest_forecast_for_event

IST = ZoneInfo("Asia/Kolkata")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_WAIT_MINUTES = 24 * 60


class JourneyValidationError(ValueError):
    pass


def check_journey(
    connection: sqlite3.Connection,
    catalog: Mapping[str, Any],
    *,
    first_train: str,
    boarding_station: str,
    change_station: str,
    second_train: str,
    destination: str,
    boarding_date: date,
    minimum_transfer_minutes: int = 30,
    prediction_time: datetime | None = None,
    include_alternatives: bool = False,
) -> dict[str, Any]:
    if minimum_transfer_minutes < 0:
        raise JourneyValidationError("minimum_transfer_minutes cannot be negative.")
    observed_at = prediction_time or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        raise JourneyValidationError("prediction_time must include a timezone.")

    first = _train(catalog, first_train)
    second = _train(catalog, second_train)
    first_board, first_change = _ordered_halts(
        first,
        boarding_station,
        change_station,
        origin_time="departure",
        destination_time="arrival",
        train_number=first_train,
    )
    second_change, second_destination = _ordered_halts(
        second,
        change_station,
        destination,
        origin_time="departure",
        destination_time="arrival",
        train_number=second_train,
    )

    first_source_date = boarding_date - timedelta(
        days=_day_offset(first_board, "departureDay") - 1
    )
    _check_running_day(first, first_train, first_source_date)
    first_boarding_at = _scheduled_datetime(
        first_source_date,
        first_board,
        "departure",
        "departureDay",
        first_train,
    )
    first_arrival_at = _scheduled_datetime(
        first_source_date,
        first_change,
        "arrival",
        "arrivalDay",
        first_train,
    )

    change_date = first_arrival_at.date()
    second_source_date = change_date - timedelta(
        days=_day_offset(second_change, "departureDay") - 1
    )
    _check_running_day(second, second_train, second_source_date)
    second_departure_at = _scheduled_datetime(
        second_source_date,
        second_change,
        "departure",
        "departureDay",
        second_train,
    )
    second_arrival_at = _scheduled_datetime(
        second_source_date,
        second_destination,
        "arrival",
        "arrivalDay",
        second_train,
    )

    scheduled_buffer = int(
        (second_departure_at - first_arrival_at).total_seconds() // 60
    )
    first_estimate = predict_delay(
        connection,
        catalog,
        first_train,
        change_station,
        first_source_date,
        "arrival",
        observed_at,
    )
    second_estimate = predict_delay(
        connection,
        catalog,
        second_train,
        change_station,
        second_source_date,
        "departure",
        observed_at,
    )
    miss_probability = _miss_probability(
        first_estimate,
        second_estimate,
        scheduled_buffer,
        minimum_transfer_minutes,
    )
    if miss_probability is None:
        risk_level = "unknown"
        risk_confidence = "insufficient"
    else:
        risk_level = (
            "green"
            if miss_probability < 20
            else "yellow"
            if miss_probability <= 50
            else "red"
        )
        risk_confidence = (
            "medium"
            if first_estimate.confidence == "medium"
            and second_estimate.confidence == "medium"
            else "low"
        )

    weather = {
        "first_train_arrival": latest_forecast_for_event(
            connection,
            change_station,
            first_arrival_at.isoformat(),
            observed_at,
        ),
        "second_train_departure": latest_forecast_for_event(
            connection,
            change_station,
            second_departure_at.isoformat(),
            observed_at,
        ),
        "effect_applied": False,
    }
    warnings = []
    if scheduled_buffer < minimum_transfer_minutes:
        warnings.append(
            f"Scheduled buffer is {scheduled_buffer} minutes, below the "
            f"required {minimum_transfer_minutes} minutes."
        )
    if miss_probability is None:
        warnings.append(
            "Miss probability is unknown because at least one delay distribution "
            f"has fewer than {MINIMUM_HISTORY_SAMPLES} observed samples."
        )

    triggered_by = []
    if risk_level in {"yellow", "red"}:
        triggered_by.append(f"risk_{risk_level}")
    if scheduled_buffer < minimum_transfer_minutes:
        triggered_by.append("scheduled_buffer_below_minimum")
    if risk_level == "unknown" and include_alternatives:
        triggered_by.append("unknown_risk_requested")
    if triggered_by:
        alternatives = _search_alternatives(
            connection,
            catalog,
            boarding_station=boarding_station,
            change_station=change_station,
            destination=destination,
            first_boarding_at=first_boarding_at,
            first_arrival_at=first_arrival_at,
            second_departure_at=second_departure_at,
            second_arrival_at=second_arrival_at,
            first_estimate=first_estimate,
            second_estimate=second_estimate,
            minimum_transfer_minutes=minimum_transfer_minutes,
            prediction_time=observed_at,
            alternatives_requested=include_alternatives,
            triggered_by=triggered_by,
        )
    else:
        alternatives = _empty_alternatives(
            include_alternatives,
            reason="Search was not triggered by the connection risk or scheduled buffer.",
        )

    return {
        "valid": True,
        "first_train": {
            "train_number": first_train,
            "train_name": cached_train_name(first, first_train),
            "source_departure_date": first_source_date.isoformat(),
            "boarding_station": boarding_station,
            "boarding_at": first_boarding_at.isoformat(),
            "change_station": change_station,
            "change_arrival_at": first_arrival_at.isoformat(),
            "arrival_delay_estimate": first_estimate.as_dict(),
        },
        "second_train": {
            "train_number": second_train,
            "train_name": cached_train_name(second, second_train),
            "source_departure_date": second_source_date.isoformat(),
            "change_station": change_station,
            "change_departure_at": second_departure_at.isoformat(),
            "destination": destination,
            "destination_arrival_at": second_arrival_at.isoformat(),
            "departure_delay_estimate": second_estimate.as_dict(),
        },
        "scheduled_buffer_minutes": scheduled_buffer,
        "minimum_transfer_minutes": minimum_transfer_minutes,
        "scheduled_buffer_meets_minimum": (
            scheduled_buffer >= minimum_transfer_minutes
        ),
        "miss_probability_percent": (
            round(miss_probability, 1) if miss_probability is not None else "unknown"
        ),
        "risk_level": risk_level,
        "confidence": risk_confidence,
        "probability_method": (
            "Empirical Cartesian pairing of prior observed first-train arrival "
            "delays and second-train departure delays. A pair misses when "
            "scheduled_buffer - first_arrival_delay + second_departure_delay is "
            "below the minimum transfer time. This assumes independent delays; "
            "weather is displayed separately and is not included."
            if miss_probability is not None
            else (
                "unknown: both event distributions need at least "
                f"{MINIMUM_HISTORY_SAMPLES} observed samples"
            )
        ),
        "weather_forecasts": weather,
        "warnings": warnings,
        "alternatives": alternatives,
    }


def _search_alternatives(
    connection: sqlite3.Connection,
    catalog: Mapping[str, Any],
    *,
    boarding_station: str,
    change_station: str,
    destination: str,
    first_boarding_at: datetime,
    first_arrival_at: datetime,
    second_departure_at: datetime,
    second_arrival_at: datetime,
    first_estimate: DelayEstimate,
    second_estimate: DelayEstimate,
    minimum_transfer_minutes: int,
    prediction_time: datetime,
    alternatives_requested: bool,
    triggered_by: list[str],
) -> dict[str, Any]:
    later_options = _later_second_train_options(
        connection,
        catalog,
        first_estimate=first_estimate,
        first_arrival_at=first_arrival_at,
        original_second_departure_at=second_departure_at,
        original_destination_arrival_at=second_arrival_at,
        change_station=change_station,
        destination=destination,
        minimum_transfer_minutes=minimum_transfer_minutes,
        prediction_time=prediction_time,
    )
    earlier_options = _earlier_first_train_options(
        connection,
        catalog,
        second_estimate=second_estimate,
        original_first_boarding_at=first_boarding_at,
        original_first_arrival_at=first_arrival_at,
        original_second_departure_at=second_departure_at,
        original_destination_arrival_at=second_arrival_at,
        boarding_station=boarding_station,
        change_station=change_station,
        minimum_transfer_minutes=minimum_transfer_minutes,
        prediction_time=prediction_time,
    )
    has_options = bool(
        later_options["known_risk_options"]
        or later_options["unknown_risk_options"]
        or earlier_options["known_risk_options"]
        or earlier_options["unknown_risk_options"]
    )
    return {
        "searched": True,
        "requested": alternatives_requested,
        "triggered_by": triggered_by,
        "search_scope": (
            "Cached services in train_catalog.json only; transfers must use "
            "the same station code."
        ),
        "later_second_trains": later_options,
        "earlier_first_trains": earlier_options,
        "reason": (
            None
            if has_options
            else (
                "No alternatives met the local schedule, running-day, station, "
                "time, minimum-buffer, and 24-hour waiting constraints."
            )
        ),
    }


def _empty_alternatives(
    requested: bool,
    *,
    reason: str,
) -> dict[str, Any]:
    empty_group = {
        "known_risk_options": [],
        "unknown_risk_options": [],
        "reason": reason,
    }
    return {
        "searched": False,
        "requested": requested,
        "triggered_by": [],
        "search_scope": (
            "Cached services in train_catalog.json only; transfers must use "
            "the same station code."
        ),
        "later_second_trains": empty_group,
        "earlier_first_trains": empty_group.copy(),
        "reason": reason,
    }


def _later_second_train_options(
    connection: sqlite3.Connection,
    catalog: Mapping[str, Any],
    *,
    first_estimate: DelayEstimate,
    first_arrival_at: datetime,
    original_second_departure_at: datetime,
    original_destination_arrival_at: datetime,
    change_station: str,
    destination: str,
    minimum_transfer_minutes: int,
    prediction_time: datetime,
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, date]] = set()
    for candidate_number in catalog:
        if not isinstance(candidate_number, str):
            continue
        try:
            train = _train(catalog, candidate_number)
            change_stop, destination_stop = _ordered_halts(
                train,
                change_station,
                destination,
                origin_time="departure",
                destination_time="arrival",
                train_number=candidate_number,
            )
            change_day = _day_offset(change_stop, "departureDay")
        except JourneyValidationError:
            continue

        for departure_date in (
            first_arrival_at.date(),
            first_arrival_at.date() + timedelta(days=1),
        ):
            source_date = departure_date - timedelta(days=change_day - 1)
            key = (candidate_number, source_date)
            if key in seen:
                continue
            try:
                _check_running_day(train, candidate_number, source_date)
                departure_at = _scheduled_datetime(
                    source_date,
                    change_stop,
                    "departure",
                    "departureDay",
                    candidate_number,
                )
                arrival_at = _scheduled_datetime(
                    source_date,
                    destination_stop,
                    "arrival",
                    "arrivalDay",
                    candidate_number,
                )
            except JourneyValidationError:
                continue
            wait_minutes = (departure_at - first_arrival_at).total_seconds() / 60
            if (
                departure_at <= original_second_departure_at
                or departure_at < prediction_time
                or arrival_at < prediction_time
                or arrival_at <= departure_at
                or wait_minutes < minimum_transfer_minutes
                or wait_minutes > MAX_WAIT_MINUTES
            ):
                continue
            seen.add(key)
            estimate = predict_delay(
                connection,
                catalog,
                candidate_number,
                change_station,
                source_date,
                "departure",
                prediction_time,
            )
            candidates.append(
                _candidate_result(
                    candidate_number=candidate_number,
                    source_date=source_date,
                    departure_station=change_station,
                    departure_at=departure_at,
                    arrival_station=destination,
                    arrival_at=arrival_at,
                    candidate_name=cached_train_name(train, candidate_number),
                    destination_arrival_at=arrival_at,
                    original_destination_arrival_at=original_destination_arrival_at,
                    scheduled_buffer=int(wait_minutes),
                    first_estimate=first_estimate,
                    second_estimate=estimate,
                    minimum_transfer_minutes=minimum_transfer_minutes,
                )
            )
    return _rank_candidates(candidates)


def _earlier_first_train_options(
    connection: sqlite3.Connection,
    catalog: Mapping[str, Any],
    *,
    second_estimate: DelayEstimate,
    original_first_boarding_at: datetime,
    original_first_arrival_at: datetime,
    original_second_departure_at: datetime,
    original_destination_arrival_at: datetime,
    boarding_station: str,
    change_station: str,
    minimum_transfer_minutes: int,
    prediction_time: datetime,
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, date]] = set()
    if (
        original_second_departure_at < prediction_time
        or original_destination_arrival_at < prediction_time
    ):
        return _rank_candidates(candidates)

    today = prediction_time.astimezone(IST).date()
    for candidate_number in catalog:
        if not isinstance(candidate_number, str):
            continue
        try:
            train = _train(catalog, candidate_number)
            board_stop, change_stop = _ordered_halts(
                train,
                boarding_station,
                change_station,
                origin_time="departure",
                destination_time="arrival",
                train_number=candidate_number,
            )
            board_day = _day_offset(board_stop, "departureDay")
        except JourneyValidationError:
            continue

        earliest_source_date = today - timedelta(days=board_day - 1)
        latest_source_date = original_first_boarding_at.date() - timedelta(
            days=board_day - 1
        )
        source_date = earliest_source_date
        while source_date <= latest_source_date:
            key = (candidate_number, source_date)
            try:
                _check_running_day(train, candidate_number, source_date)
                boarding_at = _scheduled_datetime(
                    source_date,
                    board_stop,
                    "departure",
                    "departureDay",
                    candidate_number,
                )
                arrival_at = _scheduled_datetime(
                    source_date,
                    change_stop,
                    "arrival",
                    "arrivalDay",
                    candidate_number,
                )
            except JourneyValidationError:
                source_date += timedelta(days=1)
                continue
            wait_minutes = (
                original_second_departure_at - arrival_at
            ).total_seconds() / 60
            if (
                key not in seen
                and boarding_at >= prediction_time
                and boarding_at < original_first_boarding_at
                and arrival_at < original_first_arrival_at
                and arrival_at > boarding_at
                and wait_minutes >= minimum_transfer_minutes
                and wait_minutes <= MAX_WAIT_MINUTES
            ):
                seen.add(key)
                estimate = predict_delay(
                    connection,
                    catalog,
                    candidate_number,
                    change_station,
                    source_date,
                    "arrival",
                    prediction_time,
                )
                candidates.append(
                    _candidate_result(
                        candidate_number=candidate_number,
                        source_date=source_date,
                        departure_station=boarding_station,
                        departure_at=boarding_at,
                        arrival_station=change_station,
                        arrival_at=arrival_at,
                        candidate_name=cached_train_name(train, candidate_number),
                        destination_arrival_at=original_destination_arrival_at,
                        original_destination_arrival_at=original_destination_arrival_at,
                        scheduled_buffer=int(wait_minutes),
                        first_estimate=estimate,
                        second_estimate=second_estimate,
                        minimum_transfer_minutes=minimum_transfer_minutes,
                    )
                )
            source_date += timedelta(days=1)
    return _rank_candidates(candidates)


def _candidate_result(
    *,
    candidate_number: str,
    source_date: date,
    departure_station: str,
    departure_at: datetime,
    arrival_station: str,
    arrival_at: datetime,
    candidate_name: str,
    destination_arrival_at: datetime,
    original_destination_arrival_at: datetime,
    scheduled_buffer: int,
    first_estimate: DelayEstimate,
    second_estimate: DelayEstimate,
    minimum_transfer_minutes: int,
) -> dict[str, Any]:
    probability = _miss_probability(
        first_estimate,
        second_estimate,
        scheduled_buffer,
        minimum_transfer_minutes,
    )
    risk_level = _risk_level(probability)
    confidence = (
        "insufficient"
        if probability is None
        else "medium"
        if first_estimate.confidence == "medium"
        and second_estimate.confidence == "medium"
        else "low"
    )
    return {
        "train_number": candidate_number,
        "train_name": candidate_name,
        "source_departure_date": source_date.isoformat(),
        "departure_station": departure_station,
        "departure_at": departure_at.isoformat(),
        "arrival_station": arrival_station,
        "arrival_at": arrival_at.isoformat(),
        "destination_arrival_at": destination_arrival_at.isoformat(),
        "scheduled_buffer_minutes": scheduled_buffer,
        "change_in_destination_arrival_minutes": int(
            (destination_arrival_at - original_destination_arrival_at).total_seconds()
            // 60
        ),
        "sample_counts": {
            "first_train_arrival": first_estimate.sample_count,
            "second_train_departure": second_estimate.sample_count,
        },
        "confidence": confidence,
        "miss_probability_percent": (
            round(probability, 1) if probability is not None else "unknown"
        ),
        "risk_level": risk_level,
        "seat_availability": "not checked",
    }


def _rank_candidates(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    known = [
        candidate
        for candidate in candidates
        if candidate["risk_level"] != "unknown"
    ]
    unknown = [
        candidate
        for candidate in candidates
        if candidate["risk_level"] == "unknown"
    ]
    known.sort(
        key=lambda candidate: (
            candidate["miss_probability_percent"],
            candidate["destination_arrival_at"],
        )
    )
    unknown.sort(
        key=lambda candidate: (
            candidate["destination_arrival_at"],
            candidate["departure_at"],
        )
    )
    known_selected = known[:3]
    unknown_selected = unknown[: max(0, 3 - len(known_selected))]
    selected_count = len(known_selected) + len(unknown_selected)
    return {
        "known_risk_options": known_selected,
        "unknown_risk_options": unknown_selected,
        "omitted_known_risk_count": len(known) - len(known_selected),
        "omitted_unknown_risk_count": len(unknown) - len(unknown_selected),
        "reason": (
            None
            if selected_count
            else (
                "No local-catalog train met the station, running-day, current-time, "
                "minimum-buffer, and 24-hour waiting constraints."
            )
        ),
    }


def _risk_level(probability: float | None) -> str:
    if probability is None:
        return "unknown"
    if probability < 20:
        return "green"
    if probability <= 50:
        return "yellow"
    return "red"


def _miss_probability(
    first: DelayEstimate,
    second: DelayEstimate,
    scheduled_buffer: int,
    minimum_transfer_minutes: int,
) -> float | None:
    if (
        len(first.adjusted_samples) < MINIMUM_HISTORY_SAMPLES
        or len(second.adjusted_samples) < MINIMUM_HISTORY_SAMPLES
    ):
        return None
    combinations = [
        scheduled_buffer - arrival_delay + departure_delay
        for arrival_delay in first.adjusted_samples
        for departure_delay in second.adjusted_samples
    ]
    misses = sum(
        buffer < minimum_transfer_minutes
        for buffer in combinations
    )
    return misses * 100.0 / len(combinations)


def _train(catalog: Mapping[str, Any], train_number: str) -> dict[str, Any]:
    train = catalog.get(train_number)
    if not isinstance(train, dict):
        raise JourneyValidationError(
            f"Train {train_number} has no cached details in train_catalog.json."
        )
    if not isinstance(train.get("schedule"), list):
        raise JourneyValidationError(f"Train {train_number} has no cached schedule.")
    return train


def _ordered_halts(
    train: Mapping[str, Any],
    origin_code: str,
    destination_code: str,
    *,
    origin_time: str,
    destination_time: str,
    train_number: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    schedule = train["schedule"]
    origins = [
        stop
        for stop in schedule
        if isinstance(stop, dict)
        and stop.get("stationCode") == origin_code
        and stop.get("isHalt") is True
        and stop.get(origin_time)
        and stop.get("sequence") is not None
    ]
    destinations = [
        stop
        for stop in schedule
        if isinstance(stop, dict)
        and stop.get("stationCode") == destination_code
        and stop.get("isHalt") is True
        and stop.get(destination_time)
        and stop.get("sequence") is not None
    ]
    ordered = [
        (origin, destination)
        for origin in origins
        for destination in destinations
        if origin["sequence"] < destination["sequence"]
    ]
    if not ordered:
        raise JourneyValidationError(
            f"Train {train_number} must halt at {origin_code} before "
            f"{destination_code}, with scheduled {origin_time} and "
            f"{destination_time} respectively."
        )
    return min(
        ordered,
        key=lambda pair: pair[1]["sequence"] - pair[0]["sequence"],
    )


def _day_offset(stop: Mapping[str, Any], field: str) -> int:
    value = stop.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise JourneyValidationError(f"Cached schedule has an invalid {field}.")
    return value


def _scheduled_datetime(
    source_date: date,
    stop: Mapping[str, Any],
    time_field: str,
    day_field: str,
    train_number: str,
) -> datetime:
    time_text = stop.get(time_field)
    if not isinstance(time_text, str):
        raise JourneyValidationError(
            f"Train {train_number} has no scheduled {time_field} at "
            f"{stop.get('stationCode')}."
        )
    try:
        schedule_time = time.fromisoformat(time_text)
    except ValueError as error:
        raise JourneyValidationError(
            f"Train {train_number} has an invalid schedule time at "
            f"{stop.get('stationCode')}."
        ) from error
    event_date = source_date + timedelta(days=_day_offset(stop, day_field) - 1)
    return datetime.combine(event_date, schedule_time, tzinfo=IST)


def _check_running_day(
    train: Mapping[str, Any],
    train_number: str,
    source_date: date,
) -> None:
    run_days = train.get("runDays")
    if not isinstance(run_days, list) or not all(
        isinstance(day, str) for day in run_days
    ):
        raise JourneyValidationError(f"Train {train_number} has no valid run days.")
    weekday = WEEKDAYS[source_date.weekday()]
    if weekday not in {day.lower() for day in run_days}:
        raise JourneyValidationError(
            f"Train {train_number} does not run on its source date "
            f"{source_date.isoformat()} ({weekday})."
        )
