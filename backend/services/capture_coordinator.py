"""Durable camera requests: approach distance windows, pickup and drop evidence."""
from datetime import datetime
from uuid import uuid4
from sqlalchemy import select
from sqlalchemy.orm import Session
from backend.core.events import utcnow, aware
from backend.core.persistence import CameraCycle, CaptureJob, Event, LatestObservation, Machine, Operation
from backend.services.ocr import merge_identity


class CaptureCoordinator:
    DROP_LIFT_DISTANCES_MM = (650, 900, 1150, 1450)

    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings

    def _latest_valid_distance(self, session, now):
        source = 'sim-uc30' if self.settings.simulator_enabled else 'uc30'
        row = session.scalars(select(Event).join(LatestObservation, LatestObservation.event_id == Event.id)
            .where(LatestObservation.rst_id == self.settings.rst_id,
                   LatestObservation.kind == 'sensor', LatestObservation.source == source)).first()
        valid = (row is not None and 0 <= (now - aware(row.source_time)).total_seconds() <= self.settings.freshness_seconds
            and row.payload.get('connected') is True and row.payload.get('quality') == 'valid'
            and row.payload.get('simulated') == self.settings.simulator_enabled
            and type(row.payload.get('value')) in (int, float)
            and 350 <= row.payload['value'] <= 3400)
        return row if valid else None

    def queue(self, session, cameras, batch, phase, operation=None):
        for camera in cameras:
            session.add(CaptureJob(id=str(uuid4()), camera_id=camera, batch_id=batch, phase=phase,
                operation_id=operation, capture_mode=self.settings.camera_mode,
                fail_recognition=False, status='PENDING', created_at=utcnow(), attempts=0))

    def step(self):
        if not self.settings.automatic_capture_enabled:
            return
        now = utcnow()
        with Session(self.engine) as session, session.begin():
            cycle = session.get(CameraCycle, self.settings.rst_id, with_for_update=True)
            if cycle is None:
                cycle = CameraCycle(rst_id=self.settings.rst_id, details={})
                session.add(cycle)
            data = dict(cycle.details)
            machine = session.get(Machine, self.settings.rst_id)
            if machine is None or machine.state == 'RECOVERY_REQUIRED':
                return
            active = machine.operation_id
            if active:
                if data.get('carrying') != active:
                    batch = data.get('approach')
                    jobs = []
                    if batch and (now - datetime.fromisoformat(data['started'])).total_seconds() <= self.settings.approach_expiry_seconds:
                        jobs = session.scalars(select(CaptureJob).where(CaptureJob.batch_id == batch)).all()
                        for job in jobs:
                            job.operation_id = active
                        operation = session.get(Operation, active)
                        operation.details = dict(operation.details, approach_batch_id=batch)
                        for job in jobs:
                            event = session.get(Event, job.id)
                            if event:
                                merge_identity(
                                    operation,
                                    event.id,
                                    event.payload.get('container_number'),
                                    event.payload.get('confidence', 0),
                                    'approach',
                                    event.payload.get('status'),
                                    text_height=event.payload.get('text_height_px'),
                                    center_score=event.payload.get('center_score'),
                                    capture_distance_mm=event.payload.get('capture_distance_mm'),
                                )
                    if self.settings.side_camera_ids:
                        self.queue(session, self.settings.side_camera_ids, str(uuid4()), 'pick', active)
                    elif not jobs and self.settings.top_camera_ids:
                        # Fallback capture on PICK if fast descent or low lift skipped approach triggers.
                        self.queue(session, self.settings.top_camera_ids, str(uuid4()), 'pick', active)
                    data = {'carrying': active, 'drop_captured': [], 'carry_min_distance': None}
                elif not self.settings.side_camera_ids and self.settings.top_camera_ids:
                    # While carrying, capture a lift-off burst on top cameras as the spreader releases and rises (650 -> 1450 mm).
                    row = self._latest_valid_distance(session, now)
                    if row is not None and data.get('last_carry_event') != row.id:
                        dist = row.payload['value']
                        cmin = data.get('carry_min_distance')
                        if cmin is None or dist < cmin:
                            cmin = dist
                        drop_captured = list(data.get('drop_captured') or [])
                        if cmin <= self.settings.pick_distance_mm and dist > cmin:
                            crossed = [x for x in self.DROP_LIFT_DISTANCES_MM if cmin < x <= dist and x not in drop_captured]
                            if crossed:
                                d_batch = data.get('drop_batch') or str(uuid4())
                                self.queue(session, self.settings.top_camera_ids, d_batch, 'drop', active)
                                drop_captured.extend(crossed)
                                data['drop_batch'] = d_batch
                                data['drop_captured'] = drop_captured
                        data.update(carry_min_distance=cmin, last_carry_event=row.id)
            elif data.get('carrying'):
                operation = session.get(Operation, data['carrying'])
                if operation and operation.state == 'CONTAINER_DROPPED':
                    if self.settings.side_camera_ids:
                        self.queue(session, self.settings.side_camera_ids, str(uuid4()), 'drop', operation.id)
                    elif self.settings.top_camera_ids and not data.get('drop_captured'):
                        self.queue(session, self.settings.top_camera_ids, str(uuid4()), 'drop', operation.id)
                if self.settings.side_camera_ids:
                    data = {}  # Need a new above-rearm reading before another approach.
                else:
                    # Auto-arm immediately after DROP (which already required distance >= drop_distance_mm).
                    data = {'armed': True, 'last_distance': max(1800, self.settings.approach_rearm_mm)}
            else:
                row = self._latest_valid_distance(session, now)
                if row is None:
                    # Preserve already captured evidence briefly as the roof enters the
                    # sensor's blind zone, but require rearm before any more captures.
                    data.update(armed=False, last_distance=None)
                elif data.get('last_event') != row.id:
                    distance = row.payload['value']
                    previous = data.get('last_distance')
                    if distance >= self.settings.approach_rearm_mm:
                        data = {'armed': True}
                    elif data.get('started') and (now - datetime.fromisoformat(data['started'])).total_seconds() > self.settings.approach_expiry_seconds:
                        data = {}
                    elif data.get('armed') and previous is not None and distance < previous:
                        if distance < min(self.settings.approach_distances_mm):
                            if previous >= min(self.settings.approach_distances_mm) and not data.get('captured'):
                                if not data.get('approach'):
                                    data.update(approach=str(uuid4()), started=now.isoformat(), captured=[])
                                self.queue(session, self.settings.top_camera_ids, data['approach'], 'approach')
                                data['captured'] = list(self.settings.approach_distances_mm)
                            data['armed'] = False  # Missed the remaining view window; do not capture late.
                        else:
                            crossed = [x for x in self.settings.approach_distances_mm
                                       if distance <= x < previous and x not in data.get('captured', [])]
                            if crossed:
                                if not data.get('approach'):
                                    data.update(approach=str(uuid4()), started=now.isoformat(), captured=[])
                                # One pair at the current distance, even if a sample skipped several thresholds.
                                self.queue(session, self.settings.top_camera_ids, data['approach'], 'approach')
                                data['captured'] = data['captured'] + crossed
                    data.update(last_distance=distance, last_event=row.id)
            cycle.details = data
