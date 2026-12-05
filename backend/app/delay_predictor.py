from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from statistics import median
from typing import Any, Mapping, Sequence

MINIMUM_HISTORY_SAMPLES = 5
MEDIUM_CONFIDENCE_SAMPLES = 14
EVENT_TYPES = frozenset({"arrival", "departure"})


class PredictionInputError(ValueError):
    pass


@dataclass(frozen=True)
class DelayEstimate:
    train_number: str
    station_code: str
    source_departure_date: str
    event_type: str
    sample_count: int
    observed_days: int
    confidence: str
    p10_delay_minutes: float | None
    p50_delay_minutes: float | None
    p90_delay_minutes: float | None
    evidence_used: list[dict[str, Any]]
    method: str
    adjusted_samples: tuple[float, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "train_number": self.train_number,
            "station_code": self.station_code,
            "source_departure_date": self.source_departure_date,
            "event_type": self.event_type,
            "sample_count": self.sample_count,
            "observed_days": self.observed_days,
            "confidence": self.confidence,
            "p10_delay_minutes": self.p10_delay_minutes,
            "p50_delay_minutes": self.p50_delay_minutes,
            "p90_delay_minutes": self.p90_delay_minutes,
            "evidence_used": self.evidence_used,
            "method": self.method,
        }


def predict_delay(
    connection: sqlite3.Connection,
    catalog: Mapping[str, Any],
    train_number: str,
    station_code: str,
    source_departure_date: date,
    event_type: str,
    prediction_time: datetime,
) -> DelayEstimate:
    if event_type not in EVENT_TYPES:
        raise PredictionInputError("event_type must be arrival or departure.")
    if prediction_time.tzinfo is None:
        raise PredictionInputError("prediction_time must include a timezone.")

    train = catalog.get(train_number)
    if not isinstance(train, dict) or not isinstance(train.get("schedule"), list):
        raise PredictionInputError(f"Train {train_number} has no cached schedule.")
    target_stop = _halt_stop(train["schedule"], station_code)
    if target_stop is None:
        raise PredictionInputError(
            f"Station {station_code} is not a halt for train {train_number}."
        )

    prediction_utc = prediction_time.astimezone(timezone.utc).isoformat()
    run_date = source_departure_date.isoformat()
    target_rows = _history_rows(
        connection,
        train_number,
        station_code,
        event_type,
        run_date,
        prediction_utc,
    )
    target_values = _delay_values(target_rows)
    target_days = _observed_days(target_rows)
    selected_station = station_code
    selected_rows = target_rows
    fallback = False

    if len(target_values) < MINIMUM_HISTORY_SAMPLES:
        preceding_stops = sorted(
            (
                stop
                for stop in train["schedule"]
                if isinstance(stop, dict)
                and stop.get("isHalt") is True
                and isinstance(stop.get("sequence"), int)
                and stop["sequence"] < target_stop["sequence"]
            ),
            key=lambda stop: stop["sequence"],
            reverse=True,
        )
        for stop in preceding_stops:
            candidate_code = stop.get("stationCode")
            if not isinstance(candidate_code, str):
                continue
            candidate_rows = _history_rows(
                connection,
                train_number,
                candidate_code,
                event_type,
                run_date,
                prediction_utc,
            )
            if len(_delay_values(candidate_rows)) >= MINIMUM_HISTORY_SAMPLES:
                selected_station = candidate_code
                selected_rows = candidate_rows
                fallback = True
                break

    selected_values = _delay_values(selected_rows)
    latest_run_observation = _latest_prior_run_observation(
        connection,
        train_number,
        run_date,
        int(target_stop["sequence"]),
        prediction_utc,
    )
    adjustment: float | None = None
    if len(selected_values) >= MINIMUM_HISTORY_SAMPLES and latest_run_observation:
        observed_station = latest_run_observation["station_code"]
        observed_type = latest_run_observation["event_type"]
        reference_rows = _history_rows(
            connection,
            train_number,
            observed_station,
            observed_type,
            run_date,
            prediction_utc,
        )
        reference_values = _delay_values(reference_rows)
        if len(reference_values) >= MINIMUM_HISTORY_SAMPLES:
            adjustment = (
                float(latest_run_observation["delay_minutes"])
                - median(reference_values)
            )

    adjusted_values = tuple(
        float(value) + (adjustment or 0.0) for value in selected_values
    )
    enough_history = len(adjusted_values) >= MINIMUM_HISTORY_SAMPLES
    confidence = (
        "insufficient"
        if not enough_history
        else "low"
        if fallback or len(adjusted_values) < MEDIUM_CONFIDENCE_SAMPLES
        else "medium"
    )
    evidence: list[dict[str, Any]] = [
        {
            "kind": (
                "earlier_halt_fallback"
                if fallback
                else "same_train_station_history"
            ),
            "station_code": selected_station,
            "sample_count": len(selected_values),
            "observed_days": _observed_days(selected_rows),
        }
    ]
    if target_station_differs := (selected_station != station_code):
        evidence.insert(
            0,
            {
                "kind": "requested_station_history",
                "station_code": station_code,
                "sample_count": len(target_values),
                "observed_days": target_days,
                "fallback_used": target_station_differs,
            },
        )
    if latest_run_observation:
        evidence.append(
            {
                "kind": "latest_observed_event_in_target_run",
                "station_code": latest_run_observation["station_code"],
                "event_type": latest_run_observation["event_type"],
                "delay_minutes": latest_run_observation["delay_minutes"],
                "fetched_at": latest_run_observation["fetched_at"],
                "applied_adjustment_minutes": (
                    round(adjustment, 1) if adjustment is not None else None
                ),
            }
        )

    if enough_history:
        p10 = _quantile(adjusted_values, 0.1)
        p50 = _quantile(adjusted_values, 0.5)
        p90 = _quantile(adjusted_values, 0.9)
    else:
        p10 = p50 = p90 = None

    return DelayEstimate(
        train_number=train_number,
        station_code=station_code,
        source_departure_date=run_date,
        event_type=event_type,
        sample_count=len(selected_values),
        observed_days=_observed_days(selected_rows),
        confidence=confidence,
        p10_delay_minutes=p10,
        p50_delay_minutes=p50,
        p90_delay_minutes=p90,
        evidence_used=evidence,
        method=(
            "Linear empirical percentiles from prior observed delays at the same "
            "train/station/event. A prior halt is used only as a labelled fallback. "
            "When comparable history exists, the latest observed delay earlier in "
            "this run shifts the historical distribution by its deviation from "
            "that halt's historical median. Only observations fetched before "
            "prediction_time are eligible; the target run's target-station event "
            "is excluded."
        ),
        adjusted_samples=adjusted_values,
    )


def _history_rows(
    connection: sqlite3.Connection,
    train_number: str,
    station_code: str,
    event_type: str,
    target_run_date: str,
    prediction_utc: str,
) -> list[sqlite3.Row]:
    return connection.execute(
        """SELECT train_number, start_date, station_code, sequence, event_type,
                  delay_minutes, fetched_at
           FROM observed_training_events
           WHERE train_number = ?
             AND station_code = ?
             AND event_type = ?
             AND start_date < ?
             AND fetched_at < ?
             AND delay_minutes IS NOT NULL
           ORDER BY start_date, fetched_at""",
        (
            train_number,
            station_code,
            event_type,
            target_run_date,
            prediction_utc,
        ),
    ).fetchall()


def _latest_prior_run_observation(
    connection: sqlite3.Connection,
    train_number: str,
    run_date: str,
    target_sequence: int,
    prediction_utc: str,
) -> sqlite3.Row | None:
    return connection.execute(
        """SELECT station_code, event_type, delay_minutes, fetched_at
           FROM observed_training_events
           WHERE train_number = ?
             AND start_date = ?
             AND sequence < ?
             AND fetched_at < ?
             AND delay_minutes IS NOT NULL
           ORDER BY fetched_at DESC, sequence DESC
           LIMIT 1""",
        (train_number, run_date, target_sequence, prediction_utc),
    ).fetchone()


def _halt_stop(schedule: Sequence[Any], station_code: str) -> dict[str, Any] | None:
    for stop in schedule:
        if (
            isinstance(stop, dict)
            and stop.get("stationCode") == station_code
            and stop.get("isHalt") is True
            and isinstance(stop.get("sequence"), int)
        ):
            return stop
    return None


def _delay_values(rows: Sequence[Mapping[str, Any]]) -> list[float]:
    return [float(row["delay_minutes"]) for row in rows if row["delay_minutes"] is not None]


def _observed_days(rows: Sequence[Mapping[str, Any]]) -> int:
    return len({str(row["start_date"]) for row in rows})


def _quantile(values: Sequence[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("Cannot calculate a percentile without observations.")
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 1)
