import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.health_report import build_health_report


def main() -> int:
    report = build_health_report()
    print(f"Status: {report['status']}")
    print("Reasons:")
    for reason in report["reasons"]:
        print(f"  - {reason}")
    print(f"Last successful train fetch: {report['last_successful_train_fetch'] or 'none'}")
    print(f"Last successful weather fetch: {report['last_successful_weather_fetch'] or 'none'}")

    usage = report["requests_used_today"]
    print(
        "Requests used today: "
        f"{usage['total']}/{usage['daily_limit']} total; "
        f"{usage['automatic']}/{usage['automatic_daily_limit']} automatic"
    )
    print(f"Errors in the last 24 hours: {report['errors_last_24h']}")
    backup = report["latest_backup"]
    if backup is None:
        print("Latest automatic backup: none")
    else:
        print(
            "Latest automatic backup: "
            f"{backup['path']} at {backup['created_at']} "
            f"(integrity: {backup['integrity']})"
        )
    print(f"Runs due now: {report['due_runs_now']}")
    print("Observed days per train-station pair:")
    for bucket, count in report["observed_days_per_train_station_pair"].items():
        print(f"  {bucket} days: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
