from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

OBSERVED_TRAINING_VIEW_SQL = """
CREATE VIEW IF NOT EXISTS observed_training_events AS
SELECT train_number, start_date, station_code, sequence,
       'arrival' AS event_type, scheduled_arrival AS scheduled_time,
       actual_arrival AS actual_time, arrival_delay AS delay_minutes,
       provenance, last_updated_at, fetched_at
FROM train_snapshots
WHERE provenance = 'observed' AND actual_arrival IS NOT NULL
UNION ALL
SELECT train_number, start_date, station_code, sequence,
       'departure' AS event_type, scheduled_departure AS scheduled_time,
       actual_departure AS actual_time, departure_delay AS delay_minutes,
       provenance, last_updated_at, fetched_at
FROM train_snapshots
WHERE provenance = 'observed' AND actual_departure IS NOT NULL
"""


def load_observed_training_events(connection: Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            "SELECT * FROM observed_training_events "
            "ORDER BY train_number, start_date, sequence, event_type"
        )
    )
    return [dict(row._mapping) for row in rows]
