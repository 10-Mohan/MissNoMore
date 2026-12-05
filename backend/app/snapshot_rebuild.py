from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .collector import collector_instance_lock, parse_live_response
from .database import DATABASE_PATH
from .training_data import OBSERVED_TRAINING_VIEW_SQL

DEFAULT_LOCK_PATH = DATABASE_PATH.parent / "logs" / "collector.lock"
SNAPSHOT_COLUMNS = (
    "train_number",
    "start_date",
    "station_code",
    "sequence",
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
    "provenance",
    "station_status",
    "run_status",
    "last_updated_at",
    "fetched_at",
    "predicted_last_updated_at",
    "predicted_fetched_at",
)
MERGE_IF_PRESENT = (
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
    "station_status",
    "run_status",
    "last_updated_at",
    "predicted_last_updated_at",
    "predicted_fetched_at",
)


@dataclass(frozen=True)
class RebuildResult:
    backup_path: Path
    raw_response_count: int
    before: dict[str, int]
    after: dict[str, int]


def rebuild_snapshots_from_raw(
    database_path: Path = DATABASE_PATH,
    lock_path: Path = DEFAULT_LOCK_PATH,
) -> RebuildResult:
    if not database_path.is_file():
        raise FileNotFoundError(f"Database does not exist: {database_path}")

    with collector_instance_lock(lock_path):
        backup_path = _backup_path(database_path)
        _create_backup(database_path, backup_path)

        connection = sqlite3.connect(database_path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            _add_prediction_columns(connection)
            before = _snapshot_counts(connection)
            raw_rows = connection.execute(
                """SELECT train_number, start_date, fetched_at, response_body
                   FROM raw_live_responses
                   ORDER BY fetched_at, id"""
            ).fetchall()
            connection.execute("DELETE FROM train_snapshots")

            for raw in raw_rows:
                _, snapshots = parse_live_response(
                    raw["train_number"],
                    raw["response_body"],
                    raw["fetched_at"],
                )
                for snapshot in snapshots:
                    _merge_snapshot(connection, snapshot)

            connection.execute("DROP VIEW IF EXISTS observed_training_events")
            connection.execute(OBSERVED_TRAINING_VIEW_SQL)
            after = _snapshot_counts(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    return RebuildResult(
        backup_path=backup_path,
        raw_response_count=len(raw_rows),
        before=before,
        after=after,
    )


def _backup_path(database_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return database_path.with_name(
        f"{database_path.stem}.before_observed_rebuild_{stamp}.db"
    )


def _create_backup(database_path: Path, backup_path: Path) -> None:
    if backup_path.exists():
        raise FileExistsError(f"Refusing to overwrite backup: {backup_path}")
    with closing(sqlite3.connect(database_path)) as source:
        with closing(sqlite3.connect(backup_path)) as destination:
            source.backup(destination)
            destination.commit()


def _add_prediction_columns(connection: sqlite3.Connection) -> None:
    existing = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(train_snapshots)")
    }
    columns = {
        "predicted_arrival": "TEXT",
        "predicted_arrival_delay": "INTEGER",
        "predicted_departure": "TEXT",
        "predicted_departure_delay": "INTEGER",
        "predicted_last_updated_at": "TEXT",
        "predicted_fetched_at": "TEXT",
    }
    for name, sql_type in columns.items():
        if name not in existing:
            connection.execute(
                f"ALTER TABLE train_snapshots ADD COLUMN {name} {sql_type}"
            )


def _snapshot_counts(connection: sqlite3.Connection) -> dict[str, int]:
    row = connection.execute(
        """SELECT COUNT(*) AS rows,
                  SUM(actual_arrival IS NOT NULL) AS actual_arrivals,
                  SUM(actual_departure IS NOT NULL) AS actual_departures,
                  SUM(actual_arrival IS NOT NULL)
                    + SUM(actual_departure IS NOT NULL) AS actual_values,
                  SUM(predicted_arrival IS NOT NULL) AS predicted_arrivals,
                  SUM(predicted_departure IS NOT NULL) AS predicted_departures,
                  SUM(CASE WHEN actual_arrival IS NOT NULL
                                AND COALESCE(provenance, '') != 'observed'
                           THEN 1 ELSE 0 END)
                    + SUM(CASE WHEN actual_departure IS NOT NULL
                                    AND COALESCE(provenance, '') != 'observed'
                               THEN 1 ELSE 0 END)
                    AS invalid_actual_provenance
           FROM train_snapshots"""
    ).fetchone()
    return {key: int(row[key] or 0) for key in row.keys()}


def _merge_snapshot(
    connection: sqlite3.Connection,
    snapshot: dict[str, Any],
) -> None:
    key = (snapshot["train_number"], snapshot["start_date"], snapshot["sequence"])
    existing = connection.execute(
        """SELECT * FROM train_snapshots
           WHERE train_number = ? AND start_date = ? AND sequence = ?""",
        key,
    ).fetchone()
    if existing is None:
        columns = ", ".join(SNAPSHOT_COLUMNS)
        placeholders = ", ".join("?" for _ in SNAPSHOT_COLUMNS)
        connection.execute(
            f"INSERT INTO train_snapshots ({columns}) VALUES ({placeholders})",
            tuple(snapshot[column] for column in SNAPSHOT_COLUMNS),
        )
        return

    updates: dict[str, Any] = {
        column: snapshot[column]
        for column in MERGE_IF_PRESENT
        if snapshot.get(column) is not None
    }
    updates["fetched_at"] = snapshot["fetched_at"]
    if (
        existing["actual_arrival"] is not None
        or existing["actual_departure"] is not None
        or snapshot["actual_arrival"] is not None
        or snapshot["actual_departure"] is not None
    ):
        updates["provenance"] = "observed"
    elif snapshot.get("provenance") is not None:
        updates["provenance"] = snapshot["provenance"]

    assignments = ", ".join(f"{column} = ?" for column in updates)
    connection.execute(
        f"""UPDATE train_snapshots SET {assignments}
            WHERE train_number = ? AND start_date = ? AND sequence = ?""",
        (*updates.values(), *key),
    )
