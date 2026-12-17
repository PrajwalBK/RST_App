from __future__ import annotations
import logging
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select
from sqlalchemy.orm import Session
from backend.core.events import utcnow, aware, record
from backend.core.persistence import Event, Machine, Operation, LatestObservation
from backend.schemas import Observation
from backend.services.inclinometer import compute_tier


class StateEngine:
    """Supports both UC30 ultrasonic distance hysteresis mode (`sources=('uc30',)`)
    and dual-sensor lock+load mode (`sources=('sim-lock', 'sim-load')`).
    """
    def __init__(self, engine, rst_id, freshness=10, debounce=2, pick_load=1000, drop_load=100,
                 sources=('sim-lock', 'sim-load'), simulated=True,
                 pick_distance_mm=800, drop_distance_mm=1800,
                 tier1_altitude_m=None, tier_height_m=2.70, max_tier=5,
                 inclinometer_tier_angles_deg=(12.0, 22.0, 32.0, 42.0)):
        self.engine, self.rst_id = engine, rst_id
        self.freshness, self.debounce = freshness, debounce
        self.pick_load, self.drop_load = pick_load, drop_load
        self.sources, self.simulated = sources, simulated
        self.pick_distance_mm, self.drop_distance_mm = pick_distance_mm, drop_distance_mm
        self.tier1_altitude_m = tier1_altitude_m
        self.tier_height_m = tier_height_m
        self.max_tier = max_tier
        self.inclinometer_tier_angles_deg = tuple(inclinometer_tier_angles_deg or ())

    def recover(self):
        with Session(self.engine) as session, session.begin():
            machine = session.get(Machine, self.rst_id, with_for_update=True)
            if machine is None:
                session.add(Machine(rst_id=self.rst_id, state='IDLE', updated_at=utcnow()))
            elif machine.operation_id:
                machine.state, machine.candidate, machine.candidate_since = 'RECOVERY_REQUIRED', None, None
                operation = session.get(Operation, machine.operation_id)
                operation.state = 'RECOVERY_REQUIRED'
                logging.getLogger('rst').warning(f"[STATE] Process restart during operation -> RECOVERY_REQUIRED (Op: {operation.id})")
                record(session, Observation(source='state-engine', kind='transition', simulated=self.simulated, payload={
                    'state': 'RECOVERY_REQUIRED', 'operation_id': operation.id, 'reason': 'Process restart during operation'}), self.rst_id)

    def step(self):
        now = utcnow()
        with Session(self.engine) as session, session.begin():
            machine = session.get(Machine, self.rst_id, with_for_update=True)
            if machine is None or machine.state == 'RECOVERY_REQUIRED':
                return
            # SQL source-time ordering prevents delayed messages superseding fresh evidence.
            readings = {}
            all_latest = {}
            for row in session.scalars(select(Event).join(LatestObservation, LatestObservation.event_id == Event.id).where(
                    Event.kind == 'sensor', Event.rst_id == self.rst_id).order_by(Event.source_time.desc())):
                src = row.payload['source']
                all_latest.setdefault(src, row)
                if aware(row.source_time) >= now - timedelta(seconds=self.freshness):
                    readings.setdefault(src, row)
            pair = [readings.get(source) for source in self.sources]
            valid = all(row and row.payload.get('simulated') == self.simulated and row.payload.get('connected') and
                        row.payload.get('quality') == 'valid' for row in pair)
            if not valid:
                machine.candidate, machine.candidate_since = None, None
                faults = []
                for source in self.sources:
                    row = all_latest.get(source)
                    if row is None:
                        faults.append({'source': source, 'status': 'missing', 'age_seconds': None})
                        continue
                    age_s = round(max(0.0, (now - aware(row.source_time)).total_seconds()), 1)
                    p = row.payload or {}
                    if age_s > self.freshness:
                        faults.append({'source': source, 'status': 'stale', 'age_seconds': age_s, 'connected': p.get('connected'), 'quality': p.get('quality')})
                    elif p.get('simulated') != self.simulated:
                        faults.append({'source': source, 'status': 'simulated_mismatch', 'age_seconds': age_s})
                    elif not p.get('connected'):
                        faults.append({'source': source, 'status': 'disconnected', 'age_seconds': age_s, 'error': p.get('error')})
                    elif p.get('quality') != 'valid':
                        faults.append({'source': source, 'status': 'invalid', 'age_seconds': age_s, 'quality': p.get('quality'), 'error': p.get('error')})
                summary = '; '.join(
                    f"{f['source']}={f['status']}" + (f" (age={f['age_seconds']}s" + (f", err={f['error']}" if f.get('error') else '') + ')' if f['age_seconds'] is not None else '')
                    for f in faults
                ) or 'unknown'
                if machine.state != 'SENSOR_FAULT':
                    machine.state = 'SENSOR_FAULT'
                    logging.getLogger('rst').warning("[STATE] SENSOR_FAULT: %s", summary)
                    record(session, Observation(source='state-engine', kind='transition', simulated=self.simulated, payload={
                        'state': 'SENSOR_FAULT', 'operation_id': machine.operation_id,
                        'reason': f'Required evidence unavailable or stale: {summary}', 'faults': faults}), self.rst_id)
                return

            if machine.state == 'SENSOR_FAULT':
                machine.state = 'CONTAINER_PICKED' if machine.operation_id else 'IDLE'
                machine.updated_at = now
                logging.getLogger('rst').info(f"[STATE] Sensors reconnected -> restored state {machine.state}")

            if len(self.sources) == 1:
                # Single-sensor UC30 Ultrasonic Distance Hysteresis Mode (no IME12 twistlock sensor)
                distance_mm = pair[0].payload['value']
                if distance_mm <= self.pick_distance_mm:
                    candidate = 'PICK'
                elif distance_mm >= self.drop_distance_mm:
                    candidate = 'DROP'
                else:
                    # Inside hysteresis deadband (between pick_distance_mm and drop_distance_mm): maintain current state
                    machine.candidate, machine.candidate_since = None, None
                    if machine.state == 'SENSOR_FAULT':
                        machine.state = 'CONTAINER_PICKED' if machine.operation_id else 'IDLE'
                    return
                evidence = {'event_ids': [pair[0].id], 'distance_mm': distance_mm, 'sensor_mode': 'uc30_ultrasonic_distance', 'simulated': self.simulated}
            else:
                locked, load = pair[0].payload['value'], pair[1].payload['value']
                candidate = 'PICK' if locked is True and load >= self.pick_load else 'DROP' if locked is False and load <= self.drop_load else None
                if candidate is None:
                    machine.candidate, machine.candidate_since = None, None
                    machine.state = 'RECOVERY_REQUIRED'
                    logging.getLogger('rst').warning("[STATE] RECOVERY_REQUIRED: Contradictory evidence")
                    record(session, Observation(source='state-engine', kind='transition', simulated=self.simulated, payload={
                        'state': 'RECOVERY_REQUIRED', 'operation_id': machine.operation_id, 'reason': 'Contradictory evidence'}), self.rst_id)
                    return
                evidence = {'event_ids': [row.id for row in pair], 'simulated': self.simulated}

            if machine.candidate != candidate:
                machine.candidate, machine.candidate_since = candidate, now
                logging.getLogger('rst').info(f"[STATE] Candidate detected: {candidate} (debouncing for {self.debounce}s)")
                return
            if (now - aware(machine.candidate_since)).total_seconds() < self.debounce:
                return
            gps = session.scalars(select(Event).join(LatestObservation, LatestObservation.event_id == Event.id).where(
                LatestObservation.rst_id == self.rst_id, LatestObservation.kind == 'gps').order_by(Event.source_time.desc()).limit(1)).first()
            gps_fresh = (
                gps is not None
                and (now - aware(gps.source_time)).total_seconds() <= self.freshness
                and gps.payload.get('connected', False)
            )
            location = None if gps is None else {'event_id': gps.id, 'timestamp': aware(gps.source_time).isoformat(),
                'latitude': gps.payload['latitude'], 'longitude': gps.payload['longitude'],
                'altitude': gps.payload.get('altitude'),
                'vertical_accuracy_m': gps.payload.get('vertical_accuracy_m'),
                'fresh': gps_fresh and gps.payload.get('quality', 'valid') == 'valid',
                'precision_ready': gps.payload.get('precision_ready', False),
                'position_timestamp': gps.payload.get('position_timestamp')}
            inclin = session.scalars(select(Event).join(LatestObservation, LatestObservation.event_id == Event.id).where(
                LatestObservation.rst_id == self.rst_id, LatestObservation.kind == 'sensor',
                LatestObservation.source == 'inclinometer').order_by(Event.source_time.desc()).limit(1)).first()
            inclin_ok = (
                inclin is not None
                and (now - aware(inclin.source_time)).total_seconds() <= self.freshness
                and inclin.payload.get('connected') is True
                and inclin.payload.get('quality') == 'valid'
            )
            inclin_data = {
                'pitch': inclin.payload.get('pitch'),
                'roll': inclin.payload.get('roll'),
                'tilt_angle': inclin.payload.get('tilt_angle'),
            } if inclin_ok else {}
            tier_altitude_m = gps.payload.get('altitude') if gps_fresh else None
            tier_vert_acc_m = gps.payload.get('vertical_accuracy_m') if gps_fresh else None
            if candidate == 'DROP' and machine.operation_id and len(self.sources) == 1:
                # On DROP, the spreader has already risen 1.8m-3.4m above the container by the time
                # uc30 >= drop_distance_mm debounces. Use the RTK altitude from the last moment
                # uc30 <= pick_distance_mm (actual container release height) so DROP never reads +1 tier.
                op_for_drop = session.get(Operation, machine.operation_id)
                window_start = max(now - timedelta(seconds=25), aware(op_for_drop.picked_at)) if op_for_drop and op_for_drop.picked_at else now - timedelta(seconds=25)
                recent_uc30 = session.scalars(
                    select(Event)
                    .where(
                        Event.rst_id == self.rst_id,
                        Event.kind == 'sensor',
                        Event.source_time >= window_start,
                        Event.source_time < now,
                    )
                    .order_by(Event.source_time.desc())
                    .limit(120)
                ).all()
                release_time = None
                for ev in recent_uc30:
                    ep = ev.payload or {}
                    if ep.get('source') == self.sources[0] and isinstance(ep.get('value'), (int, float)) and ep['value'] <= self.pick_distance_mm:
                        release_time = aware(ev.source_time)
                        break
                if release_time is not None:
                    pre_gps = session.scalars(
                        select(Event)
                        .where(
                            Event.rst_id == self.rst_id,
                            Event.kind == 'gps',
                            Event.source_time <= release_time,
                            Event.source_time >= release_time - timedelta(seconds=5),
                        )
                        .order_by(Event.source_time.desc())
                        .limit(1)
                    ).first()
                    if pre_gps and pre_gps.payload and pre_gps.payload.get('connected') and pre_gps.payload.get('altitude') is not None:
                        tier_altitude_m = pre_gps.payload.get('altitude')
                        tier_vert_acc_m = pre_gps.payload.get('vertical_accuracy_m')
                        if location is not None:
                            location = dict(location, release_altitude=tier_altitude_m)
            tier_val, tier_source = compute_tier(
                altitude_m=tier_altitude_m,
                vertical_accuracy_m=tier_vert_acc_m,
                tier1_altitude_m=self.tier1_altitude_m,
                tier_height_m=self.tier_height_m,
                max_tier=self.max_tier,
                pitch_deg=inclin_data.get('pitch'),
                tilt_angle_deg=inclin_data.get('tilt_angle'),
                angle_thresholds_deg=self.inclinometer_tier_angles_deg,
            )
            if candidate == 'PICK' and machine.operation_id is None:
                if (
                    self.debounce > 0
                    and machine.state == 'CONTAINER_DROPPED'
                    and machine.updated_at is not None
                    and (now - aware(machine.updated_at)).total_seconds() < max(5.0, self.debounce * 2.5)
                ):
                    machine.candidate, machine.candidate_since = None, None
                    return
                op_details = {'pick_evidence': evidence, 'pick_location': location, 'tier': str(tier_val), 'tier_source': tier_source}
                if inclin_data:
                    op_details.update(inclin_data)
                    op_details['pick_inclinometer'] = inclin_data
                operation = Operation(id=str(uuid4()), rst_id=self.rst_id, state='CONTAINER_PICKED',
                    picked_at=now, details=op_details)
                session.add(operation)
                machine.operation_id, machine.state = operation.id, 'CONTAINER_PICKED'
            elif candidate == 'DROP' and machine.operation_id:
                operation = session.get(Operation, machine.operation_id)
                operation.state, operation.dropped_at = 'CONTAINER_DROPPED', now
                updated_details = dict(operation.details, drop_evidence=evidence, drop_location=location,
                    tier=str(tier_val), tier_source=tier_source)
                if inclin_data:
                    updated_details.update(inclin_data)
                    updated_details['drop_inclinometer'] = inclin_data
                operation.details = updated_details
                machine.state, machine.operation_id = 'CONTAINER_DROPPED', None
            else:
                if machine.state == 'SENSOR_FAULT':
                    machine.state = 'CONTAINER_PICKED' if machine.operation_id else 'IDLE'
                return
            machine.updated_at = now
            logging.getLogger('rst').info(f"[STATE] Transition confirmed -> {machine.state} (Operation ID: {operation.id}, tier={tier_val} via {tier_source})")
            record(session, Observation(source='state-engine', kind='transition', simulated=self.simulated, payload={
                'state': machine.state, 'operation_id': operation.id, 'evidence': evidence,
                'location': location, 'tier': str(tier_val), 'tier_source': tier_source, **inclin_data}), self.rst_id)
