import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.snapshot_rebuild import rebuild_snapshots_from_raw


def main() -> int:
    result = rebuild_snapshots_from_raw()
    print(f"SQLite backup: {result.backup_path}")
    print(f"Raw responses replayed: {result.raw_response_count}")
    for label, counts in (("Before", result.before), ("After", result.after)):
        print(
            f"{label}: snapshots={counts['rows']}, "
            f"actual arrival={counts['actual_arrivals']}, "
            f"actual departure={counts['actual_departures']}, "
            f"actual values={counts['actual_values']}, "
            f"predicted arrival={counts['predicted_arrivals']}, "
            f"predicted departure={counts['predicted_departures']}, "
            f"actual values without observed provenance="
            f"{counts['invalid_actual_provenance']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
