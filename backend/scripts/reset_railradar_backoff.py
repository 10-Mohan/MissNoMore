import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.railradar import clear_persistent_rate_limit_backoff


if __name__ == "__main__":
    clear_persistent_rate_limit_backoff()
    print(
        "Stored RailRadar backoff cleared. No API request was made and "
        "request counters were not changed."
    )
