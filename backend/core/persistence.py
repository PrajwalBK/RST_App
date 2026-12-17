from datetime import datetime
from typing import Optional
from sqlalchemy import JSON, DateTime, ForeignKey, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Event(Base):
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    rst_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(64))
    source_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSON)


class Outbox(Base):
    __tablename__ = "outbox"
    event_id: Mapped[str] = mapped_column(ForeignKey("events.id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(32), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Machine(Base):
    __tablename__ = 'machines'
    rst_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(32), default='IDLE')
    operation_id: Mapped[Optional[str]] = mapped_column(String(36))
    candidate: Mapped[Optional[str]] = mapped_column(String(32))
    candidate_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Operation(Base):
    __tablename__ = 'operations'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    rst_id: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(32))
    picked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    dropped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class CaptureJob(Base):
    __tablename__ = 'capture_jobs'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    camera_id: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[Optional[str]] = mapped_column(String(36))
    fail_recognition: Mapped[bool]
    status: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[Optional[str]] = mapped_column(String(128))
    batch_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    phase: Mapped[Optional[str]] = mapped_column(String(32))
    capture_mode: Mapped[Optional[str]] = mapped_column(String(16))


class CameraCycle(Base):
    __tablename__ = 'camera_cycles'
    rst_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class LatestObservation(Base):
    __tablename__ = 'latest_observations'
    rst_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey('events.id'))
    source_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def build_engine(url: str):
    options = {"connect_timeout": 3, "options": "-c statement_timeout=10000 -c lock_timeout=5000"} if url.startswith("postgresql") else {"check_same_thread": False, "timeout": 10}
    return create_engine(url, pool_pre_ping=True, connect_args=options, hide_parameters=True)
