import json
import logging
import sqlite3
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.collector import collector_instance_lock
from app.weather import (
    DEFAULT_LOCK_PATH,
    WeatherCollectionError,
    collect_weather_locked,
)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        with collector_instance_lock(DEFAULT_LOCK_PATH):
            result = collect_weather_locked(force=True)
    except (OSError, ValueError, sqlite3.Error, WeatherCollectionError) as error:
        logging.error("Weather collection failed: %s", error)
        return 1

    if result is None:
        raise RuntimeError("Forced weather collection unexpectedly skipped.")
    print(
        json.dumps(
            {
                "stations": result.station_count,
                "rows_stored": result.rows_stored,
                "requests_made": result.requests_made,
                "fetched_at": result.fetched_at,
                "backup_path": str(result.backup_path) if result.backup_path else None,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
