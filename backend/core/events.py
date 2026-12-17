from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from backend.core.persistence import Event, Outbox, LatestObservation
from backend.schemas import Observation, SensorReading, Position


def utcnow():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def record(session: Session, observation: Observation, rst_id: str):
    if observation.kind == 'sensor':
        SensorReading.model_validate(observation.payload)
    if observation.kind == 'gps':
        Position.model_validate(observation.payload)
    payload = dict(observation.payload, source=observation.source, simulated=observation.simulated)
    existing = session.get(Event, str(observation.id))
    if existing:
        if existing.payload != payload or existing.kind != observation.kind or aware(existing.source_time) != observation.timestamp:
            raise ValueError('Event ID already exists with different content')
        return existing
    event = Event(id=str(observation.id), rst_id=rst_id, kind=observation.kind,
                  source_time=observation.timestamp, recorded_at=utcnow(), payload=payload)
    session.add(event)
    session.flush()
    session.add(Outbox(event_id=event.id, state='PENDING', attempts=0, next_attempt_at=utcnow()))
    if observation.kind in ('sensor', 'gps'):
        if session.bind.dialect.name == 'postgresql':
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        statement = insert(LatestObservation).values(rst_id=rst_id, kind=observation.kind,
            source=observation.source, event_id=event.id, source_time=observation.timestamp)
        session.execute(statement.on_conflict_do_update(index_elements=['rst_id', 'kind', 'source'],
            set_={'event_id': statement.excluded.event_id, 'source_time': statement.excluded.source_time},
            where=statement.excluded.source_time > LatestObservation.source_time))
    return event


def ingest(engine, observation, rst_id):
    try:
        with Session(engine) as session, session.begin():
            record(session, observation, rst_id)
    except IntegrityError:
        # Concurrent duplicate: re-read and verify equivalence, never acknowledge conflicting data.
        with Session(engine) as session, session.begin():
            record(session, observation, rst_id)


def serialize(event):
    return {'id': event.id, 'rst_id': event.rst_id, 'kind': event.kind,
            'timestamp': aware(event.source_time).isoformat(), 'payload': event.payload}
