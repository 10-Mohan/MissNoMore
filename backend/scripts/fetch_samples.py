import argparse
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.railradar import PROJECT_ROOT, RailRadarClient, RailRadarError

SAMPLES_DIR = PROJECT_ROOT / "samples"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch raw RailRadar JSON responses for the three train endpoints."
    )
    parser.add_argument("--train-number", default="12417")
    parser.add_argument("--from-station", default="NDLS")
    parser.add_argument("--to-station", default="CNB")
    args = parser.parse_args()

    client = RailRadarClient()
    train_file_part = quote(args.train_number, safe="")
    from_file_part = quote(args.from_station, safe="")
    to_file_part = quote(args.to_station, safe="")
    requests = (
        (f"train_{train_file_part}.json", lambda: client.get_train(args.train_number, use_cache=False)),
        (
            f"train_{train_file_part}_live.json",
            lambda: client.get_live_train(args.train_number, use_cache=False),
        ),
        (
            f"trains_between_{from_file_part}_{to_file_part}.json",
            lambda: client.get_trains_between(
                args.from_station,
                args.to_station,
                use_cache=False,
            ),
        ),
    )

    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    failures = 0
    for filename, fetch in requests:
        destination = SAMPLES_DIR / filename
        try:
            response_body = fetch()
            destination.write_bytes(response_body)
            print(f"Saved {destination}")
        except (OSError, URLError, RailRadarError) as error:
            failures += 1
            print(
                f"Could not fetch or save {filename}: {error}",
                file=sys.stderr,
            )

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
