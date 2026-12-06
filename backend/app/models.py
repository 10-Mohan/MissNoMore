from sqlalchemy import Boolean, Column, Integer, LargeBinary, String, UniqueConstraint

from .database import Base


class TrainSnapshot(Base):
    __tablename__ = "train_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "train_number",
            "start_date",
            "sequence",
            name="uq_train_snapshot_run_station",
        ),
    )

    id = Column(Integer, primary_key=True)
    train_number = Column(String, nullable=False)
    start_date = Column(String, nullable=False)
    station_code = Column(String, nullable=False)
    sequence = Column(Integer, nullable=False)
    scheduled_arrival = Column(String)
    actual_arrival = Column(String)
    arrival_delay = Column(Integer)
    predicted_arrival = Column(String)
    predicted_arrival_delay = Column(Integer)
    scheduled_departure = Column(String)
    actual_departure = Column(String)
    departure_delay = Column(Integer)
    predicted_departure = Column(String)
    predicted_departure_delay = Column(Integer)
    provenance = Column(String)
    station_status = Column(String)
    run_status = Column(String)
    last_updated_at = Column(String)
    fetched_at = Column(String, nullable=False)
    predicted_last_updated_at = Column(String)
    predicted_fetched_at = Column(String)


class RawLiveResponse(Base):
    __tablename__ = "raw_live_responses"

    id = Column(Integer, primary_key=True)
    train_number = Column(String, nullable=False)
    start_date = Column(String)
    fetched_at = Column(String, nullable=False)
    response_body = Column(LargeBinary, nullable=False)


class TrainRunState(Base):
    __tablename__ = "train_run_states"
    __table_args__ = (
        UniqueConstraint("train_number", "start_date", name="uq_train_run_state"),
    )

    train_number = Column(String, primary_key=True)
    start_date = Column(String, primary_key=True)
    status = Column(String)
    last_success_at = Column(String)
    last_attempt_at = Column(String)
    last_error = Column(String)
    next_poll_at = Column(String)
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    reported_delay_minutes = Column(Integer)
    late_catchup_pending = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
    )
