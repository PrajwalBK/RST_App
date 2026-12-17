import csv
import io
import logging
import secrets
import time
import shutil
import threading
from datetime import datetime
from typing import Optional
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import AwareDatetime
from sqlalchemy import select, func, String
from sqlalchemy.orm import Session
from backend.core.events import record, serialize, utcnow, aware
from backend.core.persistence import Event, Outbox, CaptureJob, Machine, Operation
from backend.schemas import CaptureRequest, Observation, OCRResult
from backend.services.camera import task_directory


def router(engine, settings, runtime):
    routes = APIRouter(prefix='/api')
    bearer = HTTPBearer(auto_error=False)
    last_action = [0.0]
    rate_lock = threading.Lock()

    def reader(auth: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
        tokens = [settings.api_token.get_secret_value()]
        if settings.admin_token:
            tokens.append(settings.admin_token.get_secret_value())
        if not auth or not any(secrets.compare_digest(auth.credentials, token) for token in tokens):
            raise HTTPException(401, 'Authentication required')

    def admin(auth: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
        if not auth or not settings.admin_token or not secrets.compare_digest(auth.credentials, settings.admin_token.get_secret_value()):
            raise HTTPException(403, 'Administrator role required')
        with rate_lock:
            if time.monotonic() - last_action[0] < 0.4:
                raise HTTPException(429, 'Administrative action rate limit')
            last_action[0] = time.monotonic()

    def simulation():
        if not settings.simulator_enabled:
            raise HTTPException(409, 'Simulator is disabled')

    def camera_available():
        if settings.camera_mode != 'rtsp' and not settings.simulator_enabled:
            raise HTTPException(409, 'Camera capture is disabled')

    def audit(session, action, details):
        record(session, Observation(source='admin', kind='audit', payload={'action': action, **details}), settings.rst_id)

    @routes.get('/dashboard', dependencies=[Depends(reader)])
    def dashboard():
        return runtime.snapshot()

    @routes.get('/heartbeat', dependencies=[Depends(reader)])
    def heartbeat():
        return runtime.build_heartbeat()

    @routes.post('/fleet/heartbeat', dependencies=[Depends(reader)])
    def receive_fleet_heartbeat(payload: dict):
        try:
            entry = runtime.record_fleet_heartbeat(payload)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {'status': 'recorded', 'rst_id': entry['rst_id'], 'received_at': entry['received_at']}

    @routes.get('/fleet', dependencies=[Depends(reader)])
    def fleet():
        return runtime.fleet_snapshot()

    @routes.get('/events', dependencies=[Depends(reader)])
    def events(kind: Optional[str] = None, search: str = '', from_time: Optional[AwareDatetime] = None,
               to_time: Optional[AwareDatetime] = None, status: Optional[str] = None,
               offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        with Session(engine) as session:
            query = select(Event).where(Event.rst_id == settings.rst_id)
            if kind:
                query = query.where(Event.kind == kind)
            if search:
                query = query.where(Event.payload.cast(String).contains(search, autoescape=True))
            if from_time:
                query = query.where(Event.source_time >= from_time)
            if to_time:
                query = query.where(Event.source_time <= to_time)
            if status:
                query = query.where(Event.payload['status'].as_string() == status)
            total = session.scalar(select(func.count()).select_from(query.subquery()))
            return {'total': total, 'items': [dict(serialize(row), delivery=session.get(Outbox, row.id).state)
                for row in session.scalars(query.order_by(Event.source_time.desc()).offset(offset).limit(limit))]}

    @routes.get('/operations', dependencies=[Depends(reader)])
    def operations(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200), search: str = '',
                   from_time: Optional[AwareDatetime] = None, to_time: Optional[AwareDatetime] = None):
        with Session(engine) as session:
            query = select(Operation).where(Operation.rst_id == settings.rst_id)
            if search:
                query = query.where(Operation.details.cast(String).contains(search, autoescape=True))
            if from_time:
                query = query.where(Operation.picked_at >= from_time)
            if to_time:
                query = query.where(Operation.picked_at <= to_time)
            rows = session.scalars(query.order_by(Operation.picked_at.desc()).offset(offset).limit(limit))
            return [{'id': row.id, 'state': row.state, 'picked_at': aware(row.picked_at).isoformat() if row.picked_at else None,
                     'dropped_at': aware(row.dropped_at).isoformat() if row.dropped_at else None, 'details': row.details,
                     'delivery': dict(session.execute(select(Outbox.state, func.count()).join(Event).where(
                         Event.payload['operation_id'].as_string() == row.id).group_by(Outbox.state)).all())} for row in rows]

    @routes.get('/export', dependencies=[Depends(reader)])
    def export():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(['event_id', 'kind', 'timestamp', 'delivery'])
        with Session(engine) as session:
            for event, delivery in session.execute(select(Event, Outbox.state).join(Outbox).order_by(Event.source_time.desc()).limit(10000)):
                writer.writerow([event.id, event.kind, aware(event.source_time).isoformat(), delivery])
        return Response(buffer.getvalue(), media_type='text/csv', headers={'Content-Disposition': 'attachment; filename="rst-events.csv"'})

    @routes.get('/images/{event_id}', dependencies=[Depends(reader)])
    def image(event_id: str):
        with Session(engine) as session:
            event = session.get(Event, event_id)
            if not event or event.kind != 'ocr':
                raise HTTPException(404, 'Capture not found')
            path = (settings.data_dir / event.payload['image_path']).resolve()
            try:
                path.relative_to(settings.data_dir.resolve())
                is_within = True
            except ValueError:
                is_within = False
            if not is_within or not path.is_file():
                raise HTTPException(404, 'Image unavailable')
            return FileResponse(path, media_type='image/png', headers={'Cache-Control': 'private, no-store'})

    @routes.get('/captures', dependencies=[Depends(reader)])
    def captures():
        with Session(engine) as session:
            return [{'id': row.id, 'status': row.status, 'attempts': row.attempts, 'error': row.error,
                       'camera_id': row.camera_id, 'batch_id': row.batch_id, 'phase': row.phase,
                       'operation_id': row.operation_id, 'created_at': aware(row.created_at).isoformat()}
                for row in session.scalars(select(CaptureJob).order_by(CaptureJob.created_at.desc()).limit(100))]

    @routes.get('/captures/{job_id}/image', dependencies=[Depends(reader)])
    def capture_image(job_id: str):
        with Session(engine) as session:
            if not session.get(CaptureJob, job_id):
                raise HTTPException(404, 'Capture not found')
        for state in ('processed', 'pending'):
            path = task_directory(settings.data_dir, job_id, state) / 'snapshot.png'
            if path.is_file():
                return FileResponse(path, media_type='image/png', headers={'Cache-Control': 'private, no-store'})
        raise HTTPException(404, 'Snapshot not available yet')

    @routes.post('/captures/{job_id}/result', dependencies=[Depends(admin)])
    def capture_result(job_id: str, result: OCRResult):
        try:
            status = runtime.ocr.accept_result(job_id, result.model_dump())
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(409, str(error)) from None
        return {'id': job_id, 'status': status}

    @routes.post('/captures/{job_id}/retry', dependencies=[Depends(admin), Depends(camera_available)])
    def retry_capture(job_id: str):
        with Session(engine) as session, session.begin():
            job = session.get(CaptureJob, job_id, with_for_update=True)
            if not job or job.status != 'FAILED_REQUIRES_ATTENTION':
                raise HTTPException(409, 'Only failed capture jobs may be retried')
            audit(session, 'capture_retry', {'request_id': job_id, 'previous_attempts': job.attempts})
            job.status, job.attempts, job.error = 'PENDING', 0, None
        return {'id': job_id, 'status': 'PENDING'}

    @routes.get('/deliveries/failed', dependencies=[Depends(reader)])
    def failed_deliveries():
        with Session(engine) as session:
            return [{'event_id': row.event_id, 'attempts': row.attempts, 'state': row.state}
                for row in session.scalars(select(Outbox).where(Outbox.state == 'FAILED_REQUIRES_ATTENTION').limit(100))]

    @routes.post('/deliveries/{event_id}/retry', dependencies=[Depends(admin)])
    def retry_delivery(event_id: str):
        with Session(engine) as session, session.begin():
            delivery = session.get(Outbox, event_id, with_for_update=True)
            if not delivery or delivery.state != 'FAILED_REQUIRES_ATTENTION':
                raise HTTPException(409, 'Only failed deliveries may be retried')
            audit(session, 'delivery_retry', {'event_id': event_id, 'previous_attempts': delivery.attempts})
            delivery.state, delivery.attempts, delivery.next_attempt_at = 'PENDING', 0, utcnow()
        return {'event_id': event_id, 'state': 'PENDING'}

    @routes.post('/captures', status_code=202, dependencies=[Depends(admin), Depends(camera_available)])
    def capture(request: CaptureRequest):
        if settings.camera_mode == 'rtsp':
            if request.camera_id not in settings.camera_urls:
                raise HTTPException(422, 'Unknown camera ID')
            if request.fail_recognition:
                raise HTTPException(422, 'Simulation flags are unavailable for real cameras')
        if shutil.disk_usage(settings.data_dir).free < settings.minimum_free_bytes:
            raise HTTPException(507, 'Low disk space: capture rejected; existing data retained')
        with Session(engine) as session, session.begin():
            existing = session.get(CaptureJob, str(request.request_id))
            if existing:
                if existing.camera_id != request.camera_id or existing.fail_recognition != request.fail_recognition:
                    raise HTTPException(409, 'Capture ID already used')
                return {'id': existing.id, 'status': existing.status}
            machine = session.get(Machine, settings.rst_id)
            session.add(CaptureJob(id=str(request.request_id), camera_id=request.camera_id, fail_recognition=request.fail_recognition,
                operation_id=machine.operation_id if machine else None, capture_mode=settings.camera_mode,
                phase='manual', status='PENDING', created_at=utcnow(), attempts=0))
            audit(session, 'capture_requested', {'request_id': str(request.request_id)})
            logging.getLogger('rst').info(f"[ACTION] Capture requested: ID={request.request_id}, camera={request.camera_id}, fail={request.fail_recognition}")
        return {'id': str(request.request_id), 'status': 'PENDING'}

    @routes.post('/simulation/{action}', dependencies=[Depends(admin), Depends(simulation)])
    def scenario(action: str):
        valid = {'pick', 'drop', 'pause-gps', 'resume-gps', 'pause-sick', 'resume-sick'}
        if action not in valid:
            raise HTTPException(400, 'Unknown simulation action')
        with Session(engine) as session, session.begin():
            audit(session, action, {})
        logging.getLogger('rst').info(f"[ACTION] Simulation action triggered: {action}")
        if action in ('pick', 'drop'):
            runtime.evidence.loaded = action == 'pick'
        elif action.startswith('pause-'):
            runtime.paused.add(action[6:])
        else:
            runtime.paused.discard(action[7:])
        return {'action': action, 'simulated': True}

    @routes.post('/operations/reconcile', dependencies=[Depends(admin)])
    def reconcile():
        # Explicit review closes ambiguity without claiming a physical drop occurred.
        with Session(engine) as session, session.begin():
            machine = session.get(Machine, settings.rst_id, with_for_update=True)
            if not machine or machine.state != 'RECOVERY_REQUIRED':
                raise HTTPException(409, 'No operation requires reconciliation')
            if machine.operation_id:
                operation = session.get(Operation, machine.operation_id)
                operation.state = 'CLOSED_UNCONFIRMED'
            audit(session, 'manual_reconciliation', {'operation_id': machine.operation_id, 'outcome': 'CLOSED_UNCONFIRMED'})
            logging.getLogger('rst').info(f"[ACTION] Reconciled operation {machine.operation_id} -> CLOSED_UNCONFIRMED")
            machine.state, machine.operation_id, machine.candidate, machine.candidate_since = 'IDLE', None, None, None
        return {'status': 'review_recorded'}

    return routes
