import argparse
import logging
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import inspect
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
    record_run_deferred,
    record_run_error,
    record_run_network_failure,
    record_run_success,
    select_due_runs,
)
from app.database import DATABASE_PATH, engine
from app.database_backup import (
    DatabaseBackupError,
    backup_database_if_due,
    backup_database_to_path,
)
from app.railradar import (
    AUTOMATIC_DAILY_REQUEST_LIMIT,
    DAILY_REQUEST_LIMIT,
    DailyRequestLimitExceeded,
    RailRadarBackoffActive,
    RailRadarClient,
    RailRadarError,
    RailRadarNetworkError,
    RailRadarRateLimitError,
)
from app.weather import collect_weather_after_train

LOG_DIR = PROJECT_ROOT / "logs"
LOG_PATH = LOG_DIR / "collector.log"
LOCK_PATH = LOG_DIR / "collector.lock"
MIGRATION_BACKUP_DIR = PROJECT_ROOT / "backups" / "schema-changes"


@dataclass(frozen=True)
class DueCycleResult:
    exit_code: int
    stopped_reason: str | None = None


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


def backup_before_train_schema_change() -> Path | None:
    if not DATABASE_PATH.is_file():
        return None
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    required_columns = {
        "train_run_states": {
            "attempt_count",
            "reported_delay_minutes",
            "late_catchup_pending",
        },
        "train_snapshots": {
            "predicted_arrival",
            "predicted_arrival_delay",
            "predicted_departure",
            "predicted_departure_delay",
            "predicted_last_updated_at",
            "predicted_fetched_at",
        },
    }
    for table, columns in required_columns.items():
        if table in tables and not columns.issubset(
            {column["name"] for column in inspector.get_columns(table)}
        ):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
            backup_path = (
                MIGRATION_BACKUP_DIR
                / f"fog_mode_before_collector_schema_{stamp}.sqlite3"
            )
            return backup_database_to_path(DATABASE_PATH, backup_path)
    return None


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
) -> DueCycleResult:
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
    backoff = client.backoff_status()
    selected = (
        []
        if backoff is not None
        else select_due_runs(
            due_runs,
            now,
            automatic_used=automatic_used,
            total_used=total_used,
        )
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
        return DueCycleResult(
            1 if missing_catalog else 0,
            "backoff" if backoff is not None else None,
        )
    if backoff is not None:
        detail = (
            backoff.blocked_reason
            if backoff.blocked_reason
            else f"retry after {backoff.retry_at.isoformat()}"
        )
        logger.warning(
            "RailRadar backoff active; skipping this cycle: %s",
            detail,
        )
        return DueCycleResult(1 if missing_catalog else 0, "backoff")

    failures = 0
    stopped_reason = None
    for run in selected:
        attempted_at = datetime.now(timezone.utc)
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
        except RailRadarNetworkError as error:
            failures += 1
            logger.error(
                "Network unavailable; stopping cycle train=%s date=%s: %s",
                run.train_number,
                run.start_date,
                error,
            )
            try:
                with session_factory() as session:
                    record_run_network_failure(session, run, str(error), attempted_at)
            except SQLAlchemyError as state_error:
                logger.error(
                    "Could not record network failure train=%s date=%s: %s",
                    run.train_number,
                    run.start_date,
                    state_error,
                )
            stopped_reason = "network"
            break
        except RailRadarRateLimitError as error:
            failures += 1
            backoff = error.backoff
            logger.error(
                "RailRadar rate limited; stopping cycle train=%s date=%s "
                "message=%s headers=%s retry_at=%s blocked_reason=%s",
                run.train_number,
                run.start_date,
                error.message,
                backoff.headers,
                backoff.retry_at.isoformat() if backoff.retry_at else None,
                backoff.blocked_reason,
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
                        preserve_late_catchup=run.late_catchup,
                    )
            except SQLAlchemyError as state_error:
                logger.error(
                    "Could not record rate-limit state train=%s date=%s: %s",
                    run.train_number,
                    run.start_date,
                    state_error,
                )
            stopped_reason = "rate-limit"
            break
        except (RailRadarBackoffActive, DailyRequestLimitExceeded) as error:
            failures += 1
            logger.warning(
                "Request not sent; stopping cycle train=%s date=%s: %s",
                run.train_number,
                run.start_date,
                error,
            )
            try:
                with session_factory() as session:
                    record_run_deferred(session, run, str(error), attempted_at)
            except SQLAlchemyError as state_error:
                logger.error(
                    "Could not defer run train=%s date=%s: %s",
                    run.train_number,
                    run.start_date,
                    state_error,
                )
            stopped_reason = (
                "backoff"
                if isinstance(error, RailRadarBackoffActive)
                else "budget"
            )
            break
        except (
            OSError,
            ValueError,
            RailRadarError,
            SQLAlchemyError,
        ) as error:
            failures += 1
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
    return DueCycleResult(
        1 if failures or missing_catalog else 0,
        stopped_reason,
    )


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

    outcome = run_due(client, train_numbers, logger, dry_run=dry_run)
    if not dry_run and outcome.stopped_reason is None:
        collect_weather_after_train(logger)
    elif not dry_run:
        logger.info(
            "Weather fetch skipped because the collector cycle stopped: %s",
            outcome.stopped_reason,
        )
    return outcome.exit_code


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
            migration_backup = backup_before_train_schema_change()
            if migration_backup is not None:
                logger.info("Database schema backup created: %s", migration_backup)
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
    except (
        DatabaseBackupError,
        OSError,
        ValueError,
        RuntimeError,
        RailRadarError,
        SQLAlchemyError,
    ) as error:
        logger.error("Collector stopped: %s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
