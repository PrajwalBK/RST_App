import time
from datetime import timedelta
from uuid import uuid4
import httpx
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from backend.core.events import ingest, record, utcnow
from backend.core.persistence import Event, Outbox, Machine, Operation, CaptureJob
from backend.schemas import Observation, Position
from backend.services.sick import SimulatedEvidence
from backend.services.state_engine import StateEngine
from backend.services.synchronization import Synchronizer
from backend.services.watchdog import WorkerBoundary
from backend.services.runtime import Runtime
from backend.services.ocr import OCRService, valid_container


def hang():
    time.sleep(30)


def crash():
    import os
    os._exit(17)


def success():
    return 'healthy'


def test_atomic_outbox_duplicate_and_conflict(system):
    engine, settings = system
    observation = Observation(source='test', kind='audit', payload={'a': 1})
    ingest(engine, observation, settings.rst_id)
    ingest(engine, observation, settings.rst_id)
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Event)) == 1
        assert session.get(Outbox, str(observation.id)).state == 'PENDING'
    with pytest.raises(ValueError):
        ingest(engine, observation.model_copy(update={'payload': {'a': 2}}), settings.rst_id)
    with pytest.raises(RuntimeError):
        with Session(engine) as session, session.begin():
            record(session, Observation(source='test', kind='audit', payload={}), settings.rst_id)
            raise RuntimeError('Crash before commit')
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Event)) == 1


@pytest.mark.parametrize('failure', ['offline', 'server', 'wrong_ack'])
def test_sync_failure_then_recovery(system, failure):
    engine, settings = system
    observation = Observation(source='test', kind='audit', payload={})
    ingest(engine, observation, settings.rst_id)
    def failing(request):
        if failure == 'offline':
            raise httpx.ConnectError('offline')
        return httpx.Response(503 if failure == 'server' else 200, json={'event_id': 'wrong'})
    sync = Synchronizer(engine, 'https://receiver.test', 'token', settings.data_dir, httpx.MockTransport(failing))
    sync.step()
    with Session(engine) as session, session.begin():
        row = session.get(Outbox, str(observation.id))
        assert row.state == 'RETRY_WAIT'
        row.next_attempt_at = utcnow() - timedelta(seconds=1)
    sync.transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'event_id': str(observation.id)}))
    sync.step()
    with Session(engine) as session:
        assert session.get(Outbox, str(observation.id)).state == 'SYNCED'


def test_expired_lease_recovered(system):
    engine, settings = system
    observation = Observation(source='test', kind='audit', payload={})
    ingest(engine, observation, settings.rst_id)
    with Session(engine) as session, session.begin():
        row = session.get(Outbox, str(observation.id))
        row.state, row.lease_until = 'IN_PROGRESS', utcnow() - timedelta(seconds=1)
    sync = Synchronizer(engine, 'https://receiver.test', '', settings.data_dir,
        httpx.MockTransport(lambda request: httpx.Response(200, json={'event_id': str(observation.id)})))
    sync.step()
    with Session(engine) as session:
        assert session.get(Outbox, str(observation.id)).state == 'SYNCED'


@pytest.mark.parametrize('function', [hang, crash])
def test_worker_deadlock_and_crash_are_bounded(function):
    worker = WorkerBoundary(timeout=0.6, max_failures=1, cooldown=1)
    started = time.monotonic()
    with pytest.raises((TimeoutError, EOFError)):
        worker.call(function)
    assert time.monotonic() - started < 5
    with pytest.raises(RuntimeError, match='circuit'):
        worker.call(success)
    worker.blocked_until = 0
    worker.timeout = 5
    assert worker.call(success) == 'healthy'


def evidence(engine, settings, loaded, stale=False):
    adapter = SimulatedEvidence()
    adapter.loaded = loaded
    for observation in adapter.read_all():
        if stale:
            observation.timestamp = utcnow() - timedelta(minutes=1)
        ingest(engine, observation, settings.rst_id)


def test_pick_drop_dedup_and_recovery(system):
    engine, settings = system
    state = StateEngine(engine, settings.rst_id, debounce=0)
    state.recover()
    evidence(engine, settings, True)
    state.step(); state.step(); state.step()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Operation)) == 1
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_PICKED'
    evidence(engine, settings, False)
    state.step(); state.step()
    with Session(engine) as session:
        assert session.scalars(select(Operation)).one().state == 'CONTAINER_DROPPED'
    evidence(engine, settings, True)
    state.step(); state.step()
    state.recover()
    evidence(engine, settings, False)
    state.step(); state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'RECOVERY_REQUIRED'


def test_stale_evidence_cannot_pick(system):
    engine, settings = system
    state = StateEngine(engine, settings.rst_id, debounce=0)
    state.recover()
    evidence(engine, settings, True, stale=True)
    state.step(); state.step()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Operation)) == 0
        assert session.get(Machine, settings.rst_id).state == 'SENSOR_FAULT'


def test_out_of_order_gps_retains_last_known_stale_position(system):
    engine, settings = system
    for age, lat in [(20, 10), (100, 11)]:
        ingest(engine, Observation(source='gps', kind='gps', timestamp=utcnow() - timedelta(seconds=age),
            payload=Position(latitude=lat, longitude=20, speed=0, heading=0, accuracy=1, satellites=8).model_dump()), settings.rst_id)
    gps = Runtime(engine, settings).snapshot()['gps']
    assert gps['payload']['latitude'] == 10
    assert gps['fresh'] is False


@pytest.mark.parametrize('fail', [False, True])
def test_ocr_preserves_image_on_failed_recognition_and_sync(system, fail):
    engine, settings = system
    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='SIM', fail_recognition=fail, status='PENDING', created_at=utcnow(), attempts=0))
    service = OCRService(engine, settings)
    service.step()
    with Session(engine) as session:
        event = session.get(Event, job_id)
        assert event.payload['status'] == ('REVIEW_REQUIRED' if fail else 'RECOGNIZED')
        assert (settings.data_dir / event.payload['image_path']).is_file()
        checksum = event.payload['checksum']
    calls = []
    def partial(request):
        calls.append(request.method)
        return httpx.Response(200, json={'checksum': 'incorrect'})
    sync = Synchronizer(engine, 'https://receiver.test', '', settings.data_dir, httpx.MockTransport(partial))
    sync.step()
    assert calls == ['PUT']
    with Session(engine) as session, session.begin():
        row = session.get(Outbox, job_id)
        assert row.state == 'RETRY_WAIT'
        row.next_attempt_at = utcnow() - timedelta(seconds=1)
    sync.transport = httpx.MockTransport(lambda request: httpx.Response(200,
        json={'checksum': checksum} if request.method == 'PUT' else {'event_id': job_id}))
    sync.step()
    with Session(engine) as session:
        assert session.get(Outbox, job_id).state == 'SYNCED'


def test_container_checksum():
    assert valid_container('CSQU3054383')
    assert not valid_container('CSQU3054380')
    assert not valid_container('garbage')


def test_sync_batch_drains_backlog(system):
    engine, settings = system
    for _ in range(6):
        ingest(engine, Observation(source='test', kind='audit', payload={}), settings.rst_id)
    sync = Synchronizer(engine, 'https://receiver.test', '', settings.data_dir,
        httpx.MockTransport(lambda request: httpx.Response(200, json={'event_id': request.headers['Idempotency-Key']})))
    assert sync.batch(limit=4) == 4
    assert sync.batch(limit=4) == 2
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Outbox).where(Outbox.state == 'SYNCED')) == 6


def test_corrupted_message_and_timestamp_are_rejected(system):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Observation(source='bad-clock', kind='audit', timestamp=utcnow() + timedelta(hours=1), payload={})
    with pytest.raises(ValidationError):
        Position(latitude=100, longitude=0, speed=-1, heading=0, accuracy=0, satellites=1)
    with pytest.raises(ValidationError):
        Observation(source='no-timezone', kind='audit', timestamp='2026-01-01T00:00:00', payload={})
    observation = Observation(source='offset-clock', kind='audit', timestamp='2026-01-01T05:30:00+05:30', payload={})
    assert observation.timestamp.isoformat() == '2026-01-01T00:00:00+00:00'


def test_capture_in_progress_recovers_after_restart(system):
    engine, settings = system
    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='SIM', fail_recognition=False, status='IN_PROGRESS', created_at=utcnow(), attempts=1))
    service = OCRService(engine, settings)
    service.recover()
    service.step()
    with Session(engine) as session:
        assert session.get(CaptureJob, job_id).status == 'COMPLETE'
        assert session.get(Event, job_id).payload['container_number'] == 'CSQU3054383'
