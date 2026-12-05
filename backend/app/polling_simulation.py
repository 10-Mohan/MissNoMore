from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .collector import (
    MAX_RUN_AGE,
    POLL_INTERVAL,
    _next_poll_at,
    _run_window,
    plan_due_runs,
    select_due_runs,
)
from .railradar import AUTOMATIC_DAILY_REQUEST_LIMIT


@dataclass(frozen=True)
class SimulationReport:
    daily_requests: dict[str, int]
    run_requests: dict[tuple[str, str], int]
    final_fetch_due: set[tuple[str, str]]
    final_fetches: set[tuple[str, str]]

    @property
    def average_requests_per_day(self) -> float:
        return sum(self.daily_requests.values()) / len(self.daily_requests)

    @property
    def peak_requests_per_day(self) -> int:
        return max(self.daily_requests.values(), default=0)

    @property
    def missed_final_fetches(self) -> set[tuple[str, str]]:
        return self.final_fetch_due - self.final_fetches

    @property
    def unused_quota(self) -> int:
        return (
            len(self.daily_requests) * AUTOMATIC_DAILY_REQUEST_LIMIT
            - sum(self.daily_requests.values())
        )


def simulate_polling(
    catalog: dict[str, dict[str, Any]],
    train_numbers: list[str],
    start: datetime,
    days: int = 7,
    *,
    delay_minutes: int = 0,
    wake_interval: timedelta = POLL_INTERVAL,
) -> SimulationReport:
    if start.tzinfo is None:
        raise ValueError("start must be timezone-aware.")
    if days < 1:
        raise ValueError("days must be at least one.")
    if delay_minutes < 0:
        raise ValueError("delay_minutes cannot be negative.")
    if wake_interval <= timedelta(0):
        raise ValueError("wake_interval must be positive.")

    end = start + timedelta(days=days)
    daily_requests = {
        (start + timedelta(days=offset)).date().isoformat(): 0
        for offset in range(days)
    }
    run_requests: dict[tuple[str, str], int] = {}
    final_fetch_due: set[tuple[str, str]] = set()
    final_fetches: set[tuple[str, str]] = set()
    run_states: dict[tuple[str, str], dict[str, Any]] = {}

    first_run_date = start.date() - MAX_RUN_AGE
    final_run_date = end.date()
    for train_number in train_numbers:
        train = catalog.get(train_number)
        if train is None or not isinstance(train.get("runDays"), list):
            continue
        for offset in range((final_run_date - first_run_date).days + 1):
            run_date = first_run_date + timedelta(days=offset)
            if run_date.strftime("%a").lower() not in train["runDays"]:
                continue
            window = _run_window(train, run_date.isoformat())
            if window is None:
                continue
            departure, arrival = window
            final_at = arrival + timedelta(minutes=30)
            if start <= final_at < end:
                final_fetch_due.add((train_number, run_date.isoformat()))

    now = start
    while now < end:
        due_runs = plan_due_runs(catalog, train_numbers, run_states, now)
        day = now.date().isoformat()
        used_today = daily_requests.get(day, 0)
        selected = select_due_runs(
            due_runs,
            now,
            automatic_used=used_today,
            total_used=used_today,
        )
        for run in selected:
            run_key = (run.train_number, run.start_date)
            train = catalog[run.train_number]
            state = run_states.get(run_key, {})
            attempt_count = int(state.get("attempt_count") or 0) + 1
            run_requests[run_key] = run_requests.get(run_key, 0) + 1
            daily_requests[day] = daily_requests.get(day, 0) + 1

            final_at = run.scheduled_arrival + timedelta(minutes=30)
            if now >= final_at:
                final_fetches.add(run_key)
            actual_arrival = run.scheduled_arrival + timedelta(minutes=delay_minutes)
            completed = now >= actual_arrival + timedelta(minutes=30)
            reported_delay = max(
                int(state.get("reported_delay_minutes") or 0),
                delay_minutes,
            )
            next_poll = (
                None
                if completed
                else _next_poll_at(
                    run.scheduled_departure,
                    run.scheduled_arrival,
                    attempt_count,
                    now,
                    reported_delay,
                    now,
                )
            )
            run_states[run_key] = {
                "status": "completed" if completed else "running",
                "attempt_count": attempt_count,
                "last_attempt_at": now.isoformat(),
                "next_poll_at": next_poll.isoformat() if next_poll else None,
                "reported_delay_minutes": reported_delay,
            }
        now += wake_interval

    return SimulationReport(
        daily_requests=daily_requests,
        run_requests=run_requests,
        final_fetch_due=final_fetch_due,
        final_fetches=final_fetches,
    )
