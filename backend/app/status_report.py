from collections import defaultdict
from datetime import datetime
from typing import Any

EVENT_FIELDS = (
    ("arrival", "scheduled_arrival", "actual_arrival"),
    ("departure", "scheduled_departure", "actual_departure"),
)
EVENT_STATUSES = ("observed", "missing", "pending", "not_yet_due")


def classify_scheduled_events(
    snapshot_rows: list[Any],
    now: datetime,
) -> dict[str, dict[str, int]]:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware.")

    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {**{status: 0 for status in EVENT_STATUSES}, "due_events": 0}
    )
    for row in snapshot_rows:
        for event, scheduled_column, actual_column in EVENT_FIELDS:
            scheduled_value = row[scheduled_column]
            if scheduled_value is None:
                continue
            scheduled_at = datetime.fromisoformat(scheduled_value)
            if scheduled_at.tzinfo is None:
                raise ValueError(f"{scheduled_column} must include a timezone.")

            station_code = row["station_code"]
            counts = totals[station_code]
            due = scheduled_at <= now
            if due:
                counts["due_events"] += 1

            if row[actual_column] is not None and row["provenance"] == "observed":
                counts["observed"] += 1
            elif not due:
                counts["not_yet_due"] += 1
            elif row["run_status"] == "completed" or _event_reached(
                event,
                row["station_status"],
            ):
                counts["missing"] += 1
            else:
                counts["pending"] += 1

    return dict(totals)


def _event_reached(event: str, station_status: str | None) -> bool:
    if event == "arrival":
        return station_status in {"at-station", "departed"}
    return station_status == "departed"
