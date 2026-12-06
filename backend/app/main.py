import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from typing import Any, Literal, Mapping

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .collector import (
    TRAIN_CATALOG_PATH,
    TRAIN_LIST_PATH,
    cached_train_name,
    load_train_catalog,
    load_train_numbers,
)
from .connection_checker import JourneyValidationError, check_journey
from .database import DATABASE_PATH
from .delay_predictor import PredictionInputError, predict_delay

app = FastAPI(title="MissNoMore")


class TrackedStation(BaseModel):
    code: str
    name: str
    sequence: int
    arrival: str | None
    arrival_day: int | None
    departure: str | None
    departure_day: int | None


class TrackedTrain(BaseModel):
    train_number: str
    train_name: str
    running_days: list[str]
    stations: list[TrackedStation]


class DelayPredictionRequest(BaseModel):
    train_number: str = Field(min_length=1)
    station_code: str = Field(min_length=1)
    source_departure_date: date
    event_type: Literal["arrival", "departure"]
    prediction_time: datetime | None = None


class JourneyCheckRequest(BaseModel):
    first_train: str = Field(min_length=1)
    boarding_station: str = Field(min_length=1)
    change_station: str = Field(min_length=1)
    second_train: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    boarding_date: date
    minimum_transfer_minutes: int = Field(default=30, ge=0)
    include_alternatives: bool = False


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/tracked-trains", response_model=list[TrackedTrain])
def tracked_trains_endpoint() -> list[dict[str, Any]]:
    try:
        train_numbers = load_train_numbers(TRAIN_LIST_PATH)
        catalog = load_train_catalog(TRAIN_CATALOG_PATH)
        return _tracked_trains_from_catalog(train_numbers, catalog)
    except (OSError, ValueError) as error:
        raise HTTPException(
            status_code=503,
            detail=f"Tracked train catalog is unavailable: {error}",
        ) from error


@app.post("/predict-delay")
def predict_delay_endpoint(request: DelayPredictionRequest) -> dict[str, object]:
    prediction_time = request.prediction_time or datetime.now(timezone.utc)
    if prediction_time.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail="prediction_time must include a timezone.",
        )
    try:
        catalog = load_train_catalog(TRAIN_CATALOG_PATH)
        with closing(_open_readonly_database()) as connection:
            estimate = predict_delay(
                connection,
                catalog,
                request.train_number,
                request.station_code,
                request.source_departure_date,
                request.event_type,
                prediction_time,
            )
    except PredictionInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return estimate.as_dict()


@app.post("/check-journey")
def check_journey_endpoint(request: JourneyCheckRequest) -> dict[str, object]:
    try:
        catalog = load_train_catalog(TRAIN_CATALOG_PATH)
        with closing(_open_readonly_database()) as connection:
            return check_journey(
                connection,
                catalog,
                first_train=request.first_train,
                boarding_station=request.boarding_station,
                change_station=request.change_station,
                second_train=request.second_train,
                destination=request.destination,
                boarding_date=request.boarding_date,
                minimum_transfer_minutes=request.minimum_transfer_minutes,
                include_alternatives=request.include_alternatives,
            )
    except JourneyValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _open_readonly_database() -> sqlite3.Connection:
    if not DATABASE_PATH.is_file():
        raise HTTPException(status_code=503, detail="Local training database is unavailable.")
    connection = sqlite3.connect(
        DATABASE_PATH.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=5,
    )
    connection.row_factory = sqlite3.Row
    return connection


def _tracked_trains_from_catalog(
    train_numbers: list[str],
    catalog: Mapping[str, Any],
) -> list[dict[str, Any]]:
    tracked: list[dict[str, Any]] = []
    for train_number in train_numbers:
        train = catalog.get(train_number)
        if not isinstance(train, dict):
            raise ValueError(f"Train {train_number} has no cached details.")
        run_days = train.get("runDays")
        schedule = train.get("schedule")
        if (
            not isinstance(run_days, list)
            or not all(isinstance(day, str) for day in run_days)
            or not isinstance(schedule, list)
        ):
            raise ValueError(f"Train {train_number} has an invalid cached schedule.")

        stations: list[dict[str, Any]] = []
        for stop in schedule:
            if not isinstance(stop, dict) or stop.get("isHalt") is not True:
                continue
            code = stop.get("stationCode")
            sequence = stop.get("sequence")
            if (
                not isinstance(code, str)
                or isinstance(sequence, bool)
                or not isinstance(sequence, int)
            ):
                raise ValueError(f"Train {train_number} has an invalid halt station.")
            name = stop.get("stationName")
            arrival_day = stop.get("arrivalDay")
            departure_day = stop.get("departureDay")
            stations.append(
                {
                    "code": code,
                    "name": name if isinstance(name, str) and name else code,
                    "sequence": sequence,
                    "arrival": (
                        stop.get("arrival")
                        if isinstance(stop.get("arrival"), str)
                        else None
                    ),
                    "arrival_day": (
                        arrival_day
                        if isinstance(arrival_day, int)
                        and not isinstance(arrival_day, bool)
                        else None
                    ),
                    "departure": (
                        stop.get("departure")
                        if isinstance(stop.get("departure"), str)
                        else None
                    ),
                    "departure_day": (
                        departure_day
                        if isinstance(departure_day, int)
                        and not isinstance(departure_day, bool)
                        else None
                    ),
                }
            )
        stations.sort(key=lambda station: station["sequence"])
        if not stations:
            raise ValueError(f"Train {train_number} has no cached halt stations.")
        tracked.append(
            {
                "train_number": train_number,
                "train_name": cached_train_name(train, train_number),
                "running_days": run_days,
                "stations": stations,
            }
        )
    return tracked
