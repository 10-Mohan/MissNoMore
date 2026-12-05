import argparse
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.collector import TRAIN_CATALOG_PATH, TRAIN_LIST_PATH, load_train_catalog, load_train_numbers
from app.polling_simulation import SimulationReport, simulate_polling

IST = ZoneInfo("Asia/Kolkata")


def report_scenario(name: str, report: SimulationReport) -> None:
    average_unused = report.unused_quota / len(report.daily_requests)
    print(f"{name}:")
    print(f"  Average requests/day: {report.average_requests_per_day:.1f}")
    print(f"  Peak requests/day: {report.peak_requests_per_day}")
    print(
        "  Runs whose final fetch was due but never fetched: "
        f"{len(report.missed_final_fetches)}"
    )
    print(
        "  Unused quota: "
        f"{report.unused_quota} total; {average_unused:.1f}/day on average"
    )
    print(
        "  Daily requests: "
        + ", ".join(
            f"{day}={count}"
            for day, count in report.daily_requests.items()
        )
    )
    peak_run_count = max(report.run_requests.values(), default=0)
    print(f"  Peak requests for one run: {peak_run_count}/8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Simulate seven days of train polling without API calls."
    )
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--start-date", type=date.fromisoformat)
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be at least one.")

    start_date = args.start_date or (datetime.now(IST).date() + timedelta(days=1))
    start = datetime.combine(start_date, time.min, IST)
    catalog = load_train_catalog(TRAIN_CATALOG_PATH)
    train_numbers = load_train_numbers(TRAIN_LIST_PATH)
    missing = [number for number in train_numbers if number not in catalog]
    if missing:
        print(
            "Missing cached train details: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 1

    print(
        f"Simulated window: {start.isoformat()} through "
        f"{(start + timedelta(days=args.days)).isoformat()}"
    )
    print("Task cadence: 15 minutes; API calls: none")
    report_scenario(
        "On-time",
        simulate_polling(catalog, train_numbers, start, args.days),
    )
    report_scenario(
        "Six-hour delay",
        simulate_polling(
            catalog,
            train_numbers,
            start,
            args.days,
            delay_minutes=360,
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
