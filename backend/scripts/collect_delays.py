import argparse
import logging
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.collector import (
    TRAIN_CATALOG_PATH,
    TRAIN_LIST_PATH,
    cache_train_details,
    collector_instance_lock,
    collect_train,
    create_tables,
    daily_pacing_limit,
    load_run_states,
    load_train_catalog,
    load_train_numbers,
    plan_due_runs,
    record_run_attempt,
    record_run_error,
    record_run_success,
    select_due_runs,
)
from app.database import engine
from app.database_backup import DatabaseBackupError, backup_database_if_due
from app.railradar import (
    AUTOMATIC_DAILY_REQUEST_LIMIT,
    DAILY_REQUEST_LIMIT,
    DailyRequestLimitExceeded,
    RailRadarClient,
    RailRadarError,
)
from app.weather import collect_weather_after_train

LOG_DIR = PROJECT_ROOT / "logs"
LOG_PATH = LOG_DIR / "collector.log"
LOCK_PATH = LOG_DIR / "collector.lock"


def configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("fog_mode.collector")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


def refresh_catalog(
    client: RailRadarClient,
    train_numbers: list[str],
    logger: logging.Logger,
) -> int:
    failures = 0
    for train_number in train_numbers:
        try:
            fetched = cache_train_details(client, train_number)
            logger.info(
                "%s train details for %s",
                "Fetched and cached" if fetched else "Already cached",
                train_number,
            )
        except (OSError, ValueError, RailRadarError) as error:
            failures += 1
            logger.error("Train details failed for %s: %s", train_number, error)
    return failures


def run_due(
    client: RailRadarClient,
    train_numbers: list[str],
    logger: logging.Logger,
    *,
    dry_run: bool = False,
) -> int:
    catalog = load_train_catalog(TRAIN_CATALOG_PATH)
    missing_catalog = [number for number in train_numbers if number not in catalog]
    for train_number in missing_catalog:
        logger.error(
            "No cached train details for %s; run --refresh-catalog first",
            train_number,
        )

    now = datetime.now(timezone.utc)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        states = load_run_states(session)
        due_runs = plan_due_runs(catalog, train_numbers, states, now)

    total_used, automatic_used = client.usage_today()
    selected = select_due_runs(
        due_runs,
        now,
        automatic_used=automatic_used,
        total_used=total_used,
    )
    logger.info(
        "Due plan: due=%d selected=%d pace_limit=%d total_used=%d automatic_used=%d",
        len(due_runs),
        len(selected),
        daily_pacing_limit(now),
        total_used,
        automatic_used,
    )
    print(
        f"Due now: {len(due_runs)} run(s); selected this wake: {len(selected)}/5; "
        f"paced allowance today: {daily_pacing_limit(now)}/200; "
        f"automatic budget used: {automatic_used}/{AUTOMATIC_DAILY_REQUEST_LIMIT}; "
        f"shared daily total: {total_used}/{DAILY_REQUEST_LIMIT}."
    )
    for run in due_runs:
        state = "POLL" if run in selected else "DEFER"
        priority = "final-arrival priority" if run.final_fetch else "regular"
        logger.info(
            "%s train=%s date=%s scheduled_arrival=%s priority=%s",
            state,
            run.train_number,
            run.start_date,
            run.scheduled_arrival.isoformat(),
            priority,
        )
        print(
            f"{state} train={run.train_number} date={run.start_date} "
            f"scheduled_arrival={run.scheduled_arrival.isoformat()} ({priority})"
        )
    if dry_run:
        logger.info(
            "Dry run: due=%d selected=%d pace_limit=%d total_used=%d automatic_used=%d",
            len(due_runs),
            len(selected),
            daily_pacing_limit(now),
            total_used,
            automatic_used,
        )
        return 1 if missing_catalog else 0

    failures = 0
    for run in selected:
        attempted_at = datetime.now(timezone.utc)
        stop_for_budget = False
        try:
            with session_factory() as session:
                attempt_number = record_run_attempt(session, run, attempted_at)
            logger.info(
                "Attempt %d/%d train=%s date=%s",
                attempt_number,
                8,
                run.train_number,
                run.start_date,
            )
            with session_factory() as session:
                data = collect_train(
                    client,
                    session,
                    run.train_number,
                    run_date=run.start_date,
                    automatic=True,
                )
                record_run_success(
                    session,
                    run.train_number,
                    data,
                    datetime.now(timezone.utc),
                    scheduled_run=run,
                )
            logger.info(
                "Collected train=%s date=%s status=%s",
                run.train_number,
                run.start_date,
                data["status"],
            )
        except (
            OSError,
            ValueError,
            RailRadarError,
            SQLAlchemyError,
        ) as error:
            failures += 1
            stop_for_budget = isinstance(error, DailyRequestLimitExceeded)
            logger.error(
                "Collection failed train=%s date=%s: %s",
                run.train_number,
                run.start_date,
                error,
            )
            try:
                with session_factory() as session:
                    record_run_error(
                        session,
                        run.train_number,
                        run.start_date,
                        str(error),
                        attempted_at,
                        run,
                    )
            except SQLAlchemyError as state_error:
                logger.error(
                    "Could not record failure state train=%s date=%s: %s",
                    run.train_number,
                    run.start_date,
                    state_error,
                )
        if stop_for_budget:
            break
    return 1 if failures or missing_catalog else 0


def run_due_with_backup(
    client: RailRadarClient,
    train_numbers: list[str],
    logger: logging.Logger,
    *,
    dry_run: bool = False,
) -> int:
    if not dry_run:
        try:
            backup_path = backup_database_if_due()
            if backup_path is not None:
                logger.info("Automatic database backup created: %s", backup_path)
        except (DatabaseBackupError, OSError, sqlite3.Error) as error:
            logger.error(
                "Automatic database backup failed; train collection will continue: %s",
                error,
            )

    result = run_due(client, train_numbers, logger, dry_run=dry_run)
    if not dry_run:
        collect_weather_after_train(logger)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Fog Mode train delay collector.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="collect each train once")
    modes.add_argument(
        "--due",
        action="store_true",
        help="poll only active, due runs (for scheduled automation)",
    )
    modes.add_argument(
        "--refresh-catalog",
        action="store_true",
        help="fetch/cache train details, schedules, run days and stations",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show --due plan and estimated daily requests without API calls",
    )
    parser.add_argument(
        "--date",
        help="source departure date (YYYY-MM-DD), only valid with --once",
    )
    args = parser.parse_args()
    if args.dry_run and not args.due:
        parser.error("--dry-run requires --due.")
    if args.date and not args.once:
        parser.error("--date can only be used with --once.")

    logger = configure_logging()
    try:
        with collector_instance_lock(LOCK_PATH):
            train_numbers = load_train_numbers(TRAIN_LIST_PATH)
            create_tables(engine)
            client = RailRadarClient(max_retries=0 if args.due else 2)
            if args.refresh_catalog:
                return 1 if refresh_catalog(client, train_numbers, logger) else 0
            if args.due:
                return run_due_with_backup(
                    client,
                    train_numbers,
                    logger,
                    dry_run=args.dry_run,
                )

            session_factory = sessionmaker(bind=engine, expire_on_commit=False)
            failures = 0
            for train_number in train_numbers:
                try:
                    with session_factory() as session:
                        data = collect_train(
                            client,
                            session,
                            train_number,
                            run_date=args.date,
                        )
                        record_run_success(
                            session,
                            train_number,
                            data,
                            datetime.now(timezone.utc),
                        )
                    logger.info(
                        "Collected train=%s date=%s status=%s",
                        train_number,
                        data["startDate"],
                        data["status"],
                    )
                except (
                    OSError,
                    ValueError,
                    RailRadarError,
                    SQLAlchemyError,
                ) as error:
                    failures += 1
                    logger.error("Collection failed train=%s: %s", train_number, error)
            return 1 if failures else 0
    except (OSError, ValueError, RuntimeError, RailRadarError, SQLAlchemyError) as error:
        logger.error("Collector stopped: %s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
