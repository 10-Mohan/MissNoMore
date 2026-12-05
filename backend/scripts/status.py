import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.status_report import classify_scheduled_events

DATABASE_PATH = PROJECT_ROOT / "fog_mode.db"
USAGE_DATABASE_PATH = PROJECT_ROOT / ".railradar_usage.sqlite3"
LOG_PATH = PROJECT_ROOT / "logs" / "collector.log"
STATIONS_PATH = PROJECT_ROOT / "stations.json"
IST = ZoneInfo("Asia/Kolkata")


def main() -> int:
    now = datetime.now(IST)
    print(f"Status at: {now.isoformat()}")

    if USAGE_DATABASE_PATH.exists():
        with sqlite3.connect(USAGE_DATABASE_PATH) as connection:
            columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(railradar_daily_counts)"
                )
            }
            if columns:
                auto_column = "automatic_count" if "automatic_count" in columns else "0"
                row = connection.execute(
                    f"""SELECT request_count, {auto_column}
                        FROM railradar_daily_counts WHERE day = ?""",
                    (now.date().isoformat(),),
                ).fetchone()
            else:
                row = None
        total, automatic = row if row else (0, 0)
    else:
        total, automatic = 0, 0
    print(f"Requests used today: {total}/300 total; {automatic}/240 automatic")

    errors_today = 0
    if LOG_PATH.exists():
        today_prefix = now.date().isoformat()
        errors_today = sum(
            line.startswith(today_prefix) and " ERROR " in line
            for line in LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    print(f"Collector errors today: {errors_today}")

    if not DATABASE_PATH.exists():
        print("Runs collected today: 0")
        print("Last successful fetch: none")
        print("Scheduled event status by station: database not created yet")
        return 0

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        raw_rows = connection.execute(
            "SELECT train_number, start_date, fetched_at FROM raw_live_responses"
        ).fetchall()
        runs_today = {
            (row["train_number"], row["start_date"])
            for row in raw_rows
            if datetime.fromisoformat(row["fetched_at"]).astimezone(IST).date() == now.date()
        }
        latest_fetch = max(
            (row["fetched_at"] for row in raw_rows),
            default=None,
        )
        snapshot_rows = connection.execute(
            """SELECT station_code, scheduled_arrival, actual_arrival,
                      scheduled_departure, actual_departure, provenance,
                      station_status, run_status
               FROM train_snapshots"""
        ).fetchall()

    if latest_fetch:
        latest_ist = datetime.fromisoformat(latest_fetch).astimezone(IST).isoformat()
        print(f"Runs collected today: {len(runs_today)}")
        print(f"Last successful fetch: {latest_ist}")
    else:
        print("Runs collected today: 0")
        print("Last successful fetch: none")

    station_names: dict[str, str] = {}
    if STATIONS_PATH.exists():
        stations = json.loads(STATIONS_PATH.read_text(encoding="utf-8"))
        station_names = {
            station["code"]: station["name"]
            for station in stations
            if isinstance(station, dict)
            and isinstance(station.get("code"), str)
            and isinstance(station.get("name"), str)
        }

    totals = classify_scheduled_events(snapshot_rows, now)
    print("Scheduled event status by station:")
    for code, counts in sorted(totals.items()):
        due_events = counts["due_events"]
        missing = counts["missing"]
        percentage = missing * 100 / due_events if due_events else 0
        name = station_names.get(code, code)
        percentage_text = f"{percentage:.1f}%" if due_events else "n/a"
        print(
            f"  {code} ({name}): observed={counts['observed']}, "
            f"missing={missing} ({percentage_text} of {due_events} scheduled-past "
            f"events), pending={counts['pending']}, "
            f"not yet due={counts['not_yet_due']}"
        )
    if not totals:
        print("  no snapshot data")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
