import argparse
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

API_BASE_URL = "https://api.railradar.in/v1"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SAMPLES_DIR = PROJECT_ROOT / "samples"
REQUEST_TIMEOUT_SECONDS = 15


def fetch_raw_response(path: str, api_key: str) -> tuple[int, bytes]:
    request = Request(
        f"{API_BASE_URL}{path}",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Save unmodified RailRadar endpoint response bodies to samples/."
    )
    parser.add_argument("--train-number", required=True)
    parser.add_argument("--from-station", required=True)
    parser.add_argument("--to-station", required=True)
    args = parser.parse_args()

    api_key = os.environ.get("RAILRADAR_API_KEY")
    if not api_key:
        parser.error("Set the RAILRADAR_API_KEY environment variable first.")

    train_number = quote(args.train_number, safe="")
    from_station = quote(args.from_station, safe="")
    to_station = quote(args.to_station, safe="")
    requests = (
        (f"/trains/{train_number}", f"train_{train_number}.raw"),
        (f"/trains/{train_number}/live", f"train_{train_number}_live.raw"),
        (
            f"/trains/between/{from_station}/{to_station}",
            f"trains_between_{from_station}_{to_station}.raw",
        ),
    )

    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    failures = 0
    for endpoint, filename in requests:
        destination = SAMPLES_DIR / filename
        try:
            status, body = fetch_raw_response(endpoint, api_key)
        except (OSError, URLError) as error:
            failures += 1
            print(f"Request failed for {endpoint}: {error}", file=sys.stderr)
            continue

        try:
            destination.write_bytes(body)
            print(f"HTTP {status}: {destination}")
        except OSError as error:
            failures += 1
            print(f"Could not save response to {destination}: {error}", file=sys.stderr)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
