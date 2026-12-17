from __future__ import annotations
import hashlib
import logging
import random
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
import httpx
from sqlalchemy import or_, and_, select, func
from sqlalchemy.orm import Session
from backend.core.events import utcnow, serialize, aware
from backend.core.persistence import CaptureJob, Event, Operation, Outbox
from backend.services.smartyard import SmartYardClient, build_payload_from_session


class Synchronizer:
    """At-least-once delivery; supports SmartYard YardOps API (POST/PUT /yard-events) and generic receiver."""
    def __init__(
        self,
        engine,
        endpoint,
        token,
        data_dir,
        transport=None,
        device_id="EDGE-STACKER-01",
        sensor_id="US-STACKER-01",
        username="",
        password="",
        auth_url="",
    ):
        self.engine, self.endpoint, self.token = engine, endpoint, token
        self.data_dir, self.transport = Path(data_dir), transport
        self.device_id, self.sensor_id = device_id, sensor_id
        self.username, self.password, self.auth_url = username, password, auth_url
        self._yard_client = SmartYardClient(
            endpoint=endpoint,
            token=token,
            timeout=20.0,
            transport=transport,
            username=username,
            password=password,
            auth_url=auth_url,
        ) if endpoint else None
        self.last_success = False

    def _is_yardops_endpoint(self) -> bool:
        ep = (self.endpoint or "").rstrip("/").lower()
        return ep.endswith("/yard-events") or "yardops" in ep or "smartyard" in ep

    def _backfill_late_ocr(self):
        if not self.endpoint or not self._is_yardops_endpoint():
            return
        cutoff = utcnow() - timedelta(hours=2)
        candidates = []
        with Session(self.engine) as session:
            ops = session.scalars(
                select(Operation)
                .where(Operation.state == 'CONTAINER_DROPPED', Operation.picked_at >= cutoff)
                .order_by(Operation.picked_at.desc())
                .limit(20)
            ).all()
            for op in ops:
                d = op.details or {}
                cn = d.get('container_number')
                if not cn or str(cn).strip().upper() == 'UNKNOWN':
                    continue
                if int(d.get('late_backfill_attempts') or 0) >= 3:
                    continue
                if d.get('pick_synced_unknown') or d.get('drop_synced_unknown'):
                    candidates.append(op.id)
        if not candidates:
            return
        client = self._yard_client or SmartYardClient(
            endpoint=self.endpoint,
            token=self.token,
            timeout=20.0,
            transport=self.transport,
            username=self.username,
            password=self.password,
            auth_url=self.auth_url,
        )
        for op_id in candidates:
            with Session(self.engine) as session:
                op = session.get(Operation, op_id)
                if not op:
                    continue
                d = dict(op.details or {})
                cn = d.get('container_number')
                targets = []
                if d.get('pick_synced_unknown') and d.get('pick_yard_event_id') and d.get('pick_event_id'):
                    targets.append(('pick', str(d['pick_yard_event_id']), str(d['pick_event_id'])))
                if d.get('drop_synced_unknown') and d.get('drop_yard_event_id') and d.get('drop_event_id'):
                    targets.append(('drop', str(d['drop_yard_event_id']), str(d['drop_event_id'])))
                payloads = []
                for kind, yid, eid in targets:
                    ev_row = session.get(Event, eid)
                    if ev_row is not None:
                        pl, _ = build_payload_from_session(
                            session, ev_row, self.data_dir, device_id=self.device_id, sensor_id=self.sensor_id
                        )
                        payloads.append((kind, yid, eid, pl))
            if not payloads:
                continue
            ok_kinds = set()
            for kind, yid, eid, pl in payloads:
                try:
                    client.put_yard_event(yid, pl, idempotency_key=f"{eid}-late-backfill")
                    ok_kinds.add(kind)
                    logging.getLogger('rst').info(
                        "[SYNC] Late-OCR backfilled %s yard event %s with %s",
                        kind.upper(),
                        yid[:8],
                        cn,
                    )
                except Exception as exc:
                    logging.getLogger('rst').warning(
                        "[SYNC] Late-OCR backfill failed for %s %s: %s",
                        kind.upper(),
                        yid[:8],
                        type(exc).__name__,
                    )
            with Session(self.engine) as session, session.begin():
                op = session.get(Operation, op_id, with_for_update=True)
                if op:
                    d = dict(op.details or {})
                    if 'pick' in ok_kinds:
                        d['pick_synced_unknown'] = False
                    if 'drop' in ok_kinds:
                        d['drop_synced_unknown'] = False
                    d['late_backfill_attempts'] = int(d.get('late_backfill_attempts') or 0) + 1
                    op.details = d

    def batch(self, limit=25):
        deadline = time.monotonic() + 20
        count = 0
        while count < limit and time.monotonic() < deadline:
            if not self.step():
                break
            count += 1
        self._backfill_late_ocr()
        return count

    def step(self):
        self.last_success = False
        if not self.endpoint:
            return False
        now = utcnow()
        yardops_mode = self._is_yardops_endpoint()
        op_id = None
        skip_low_level = False

        with Session(self.engine) as session, session.begin():
            row = session.scalars(select(Outbox).where(or_(
                and_(Outbox.state.in_(['PENDING', 'RETRY_WAIT']), Outbox.next_attempt_at <= now),
                and_(Outbox.state == 'IN_PROGRESS', Outbox.lease_until < now)
            )).order_by(Outbox.next_attempt_at).with_for_update(skip_locked=True).limit(1)).first()
            if row is None:
                return False
            row.state, row.lease_until = 'IN_PROGRESS', now + timedelta(seconds=120)
            row.attempts += 1
            event_id, attempt = row.event_id, row.attempts
            event_row = session.get(Event, event_id)
            event = serialize(event_row)
            if yardops_mode:
                payload_dict = event_row.payload or {}
                is_op_transition = event_row.kind == 'transition' and payload_dict.get('state') in ('CONTAINER_PICKED', 'CONTAINER_DROPPED')
                if not is_op_transition:
                    skip_low_level = True
                else:
                    op_id = payload_dict.get('operation_id')
                    if op_id:
                        op_row = session.get(Operation, op_id)
                        active_jobs = session.scalar(
                            select(func.count())
                            .select_from(CaptureJob)
                            .where(
                                CaptureJob.operation_id == op_id,
                                CaptureJob.status.in_(['PENDING', 'IN_PROGRESS', 'WAITING_FOR_OCR']),
                                CaptureJob.created_at >= now - timedelta(seconds=35),
                            )
                        ) or 0
                        total_jobs = session.scalar(
                            select(func.count()).select_from(CaptureJob).where(CaptureJob.operation_id == op_id)
                        ) or 0
                        waiting_for_drop = (
                            op_row is not None
                            and op_row.state == 'CONTAINER_PICKED'
                        )
                        waiting_for_drop_burst = (
                            op_row is not None
                            and op_row.state == 'CONTAINER_DROPPED'
                            and not (op_row.details or {}).get('container_number')
                            and total_jobs > 0
                            and op_row.dropped_at is not None
                            and (now - aware(op_row.dropped_at)).total_seconds() < 5
                        )
                        waiting_for_pick_first = False
                        if payload_dict.get('state') == 'CONTAINER_DROPPED':
                            pending_pick = session.scalars(
                                select(Outbox)
                                .join(Event, Event.id == Outbox.event_id)
                                .where(
                                    Event.kind == 'transition',
                                    Outbox.event_id != event_id,
                                    Outbox.state.in_(['PENDING', 'RETRY_WAIT', 'IN_PROGRESS']),
                                )
                            ).all()
                            for p_outbox in pending_pick:
                                p_ev = session.get(Event, p_outbox.event_id)
                                p_pl = (p_ev.payload or {}) if p_ev else {}
                                if p_pl.get('operation_id') == op_id and p_pl.get('state') == 'CONTAINER_PICKED':
                                    waiting_for_pick_first = True
                                    if p_outbox.state in ('PENDING', 'RETRY_WAIT'):
                                        p_outbox.next_attempt_at = now
                                    break
                        if active_jobs > 0 or waiting_for_drop or waiting_for_drop_burst or waiting_for_pick_first:
                            # Hold PICK until DROP + OCR complete, then send PICK first and DROP immediately after with the exact same container number.
                            row.state = 'PENDING'
                            row.attempts = max(0, row.attempts - 1)
                            row.lease_until = None
                            row.next_attempt_at = now + timedelta(seconds=1 if waiting_for_pick_first else 2)
                            return True

        if skip_low_level:
            with Session(self.engine) as session, session.begin():
                row = session.get(Outbox, event_id, with_for_update=True)
                if row and row.attempts == attempt and row.state == 'IN_PROGRESS':
                    row.state = 'SYNCED'
                    row.lease_until = None
            self.last_success = True
            return True

        success = False
        terminal_conflict = False
        returned_yard_event_id = None
        synced_event_state = None
        synced_container_number = None
        backfill_pick_yard_event_id = None
        backfill_pick_event_id = None
        backfill_succeeded = False
        try:
            if yardops_mode:
                with Session(self.engine) as session:
                    event_row = session.get(Event, event_id)
                    synced_event_state = (event_row.payload or {}).get('state') if event_row else None
                    yard_payload, existing_yard_event_id = build_payload_from_session(
                        session, event_row, self.data_dir, device_id=self.device_id, sensor_id=self.sensor_id
                    )
                    raw_cn = (yard_payload.get('container') or {}).get('containerNumber')
                    synced_container_number = raw_cn if (raw_cn and str(raw_cn).strip().upper() != 'UNKNOWN') else None
                    if synced_event_state == 'CONTAINER_DROPPED' and synced_container_number and op_id:
                        op_check = session.get(Operation, op_id)
                        op_d = (op_check.details or {}) if op_check else {}
                        if op_d.get('pick_synced_unknown') and op_d.get('pick_yard_event_id') and op_d.get('pick_event_id'):
                            backfill_pick_yard_event_id = str(op_d['pick_yard_event_id'])
                            backfill_pick_event_id = str(op_d['pick_event_id'])
                client = self._yard_client or SmartYardClient(
                    endpoint=self.endpoint,
                    token=self.token,
                    timeout=20.0,
                    transport=self.transport,
                    username=self.username,
                    password=self.password,
                    auth_url=self.auth_url,
                )
                resp_data = None
                try:
                    resp_data = client.post_yard_event(yard_payload, idempotency_key=event_id)
                except httpx.HTTPStatusError as post_exc:
                    body_lower = (post_exc.response.text or "").lower()
                    if post_exc.response.status_code == 409 and "occupied" in body_lower:
                        valid_tiers = ("G", "1", "2", "3")
                        cur = str(yard_payload.get("tier") or "G").strip().upper()
                        start_idx = valid_tiers.index(cur) + 1 if cur in valid_tiers else 0
                        candidates = list(valid_tiers[start_idx:]) + list(valid_tiers[:max(0, start_idx - 1)])
                        resp_data = None
                        for next_tier in candidates:
                            if next_tier == cur:
                                continue
                            yard_payload["tier"] = next_tier
                            try:
                                resp_data = client.post_yard_event(
                                    yard_payload,
                                    idempotency_key=f"{event_id}-t{next_tier}",
                                )
                                break
                            except httpx.HTTPStatusError as retry_exc:
                                if retry_exc.response.status_code == 409 and "occupied" in (retry_exc.response.text or "").lower():
                                    post_exc = retry_exc
                                    continue
                                raise
                        if resp_data is None:
                            raise post_exc
                    else:
                        raise
                if not returned_yard_event_id and isinstance(resp_data, dict):
                    returned_yard_event_id = (
                        resp_data.get("eventId")
                        or resp_data.get("EventId")
                        or resp_data.get("id")
                        or resp_data.get("Id")
                    )
                if backfill_pick_yard_event_id and backfill_pick_event_id:
                    try:
                        with Session(self.engine) as session:
                            pick_ev_row = session.get(Event, backfill_pick_event_id)
                            if pick_ev_row is not None:
                                pick_payload, _ = build_payload_from_session(
                                    session, pick_ev_row, self.data_dir, device_id=self.device_id, sensor_id=self.sensor_id
                                )
                                client.put_yard_event(
                                    backfill_pick_yard_event_id,
                                    pick_payload,
                                    idempotency_key=f"{backfill_pick_event_id}-backfill",
                                )
                                backfill_succeeded = True
                                logging.getLogger('rst').info(
                                    "[SYNC] Backfilled PICK yard event %s with resolved container %s",
                                    backfill_pick_yard_event_id[:8],
                                    synced_container_number,
                                )
                    except Exception as bf_exc:
                        logging.getLogger('rst').warning(
                            "[SYNC] Best-effort PICK container backfill failed for %s: %s",
                            backfill_pick_yard_event_id[:8],
                            type(bf_exc).__name__,
                        )
                success = True
            else:
                headers = {'Authorization': f'Bearer {self.token}', 'Idempotency-Key': event_id}
                with httpx.Client(timeout=15, transport=self.transport, follow_redirects=False) as client:
                    payload = event['payload']
                    if payload.get('image_path'):
                        path = (self.data_dir / payload['image_path']).resolve()
                        try:
                            path.relative_to(self.data_dir.resolve())
                        except ValueError:
                            raise ValueError('Invalid image path')
                        data = path.read_bytes()
                        checksum = hashlib.sha256(data).hexdigest()
                        if checksum != payload['checksum']:
                            raise ValueError('Image checksum mismatch')
                        response = client.put(f'{self.endpoint}/images/{event_id}', content=data,
                            headers=dict(headers, **{'X-Checksum-SHA256': checksum, 'Content-Type': 'image/png'}))
                        response.raise_for_status()
                        if response.json().get('checksum') != checksum:
                            raise ValueError('Missing image acknowledgement')
                    response = client.post(f'{self.endpoint}/events', json=event, headers=headers)
                    response.raise_for_status()
                    success = response.json().get('event_id') == event_id
        except httpx.HTTPStatusError as exc:
            resp_text = (exc.response.text or "")[:200]
            resp_lower = resp_text.lower()
            if exc.response.status_code == 409:
                if any(tok in resp_lower for tok in ("duplicate", "already exists", "already recorded", "idempotency")):
                    logging.getLogger('rst').info(
                        "[SYNC] HTTP 409 duplicate already accepted for event %s: %s",
                        event_id[:8],
                        resp_text,
                    )
                    success = True
                else:
                    logging.getLogger('rst').warning(
                        "[SYNC] HTTP 409 conflict requires operator review for event %s: %s",
                        event_id[:8],
                        resp_text,
                    )
                    terminal_conflict = True
                    success = False
            else:
                logging.getLogger('rst').warning(
                    "[SYNC] HTTP %s for event %s: %s",
                    exc.response.status_code,
                    event_id[:8],
                    resp_text,
                )
                success = False
        except (httpx.HTTPError, OSError, ValueError, KeyError) as exc:
            logging.getLogger('rst').warning("[SYNC] Error for event %s: %s", event_id[:8], type(exc).__name__)
            success = False
        with Session(self.engine) as session, session.begin():
            row = session.get(Outbox, event_id, with_for_update=True)
            if row.attempts == attempt and row.state == 'IN_PROGRESS':
                row.state = 'SYNCED' if success else ('FAILED_REQUIRES_ATTENTION' if (terminal_conflict or attempt >= 20) else 'RETRY_WAIT')
                row.lease_until = None
                row.next_attempt_at = utcnow() + timedelta(seconds=min(3600, 2 ** min(attempt, 11)) + random.uniform(0, 2))
                if success and yardops_mode and op_id and returned_yard_event_id:
                    operation = session.get(Operation, op_id, with_for_update=True)
                    if operation:
                        details = dict(operation.details or {})
                        details['yard_event_id'] = str(returned_yard_event_id)
                        if synced_event_state == 'CONTAINER_PICKED':
                            details['pick_yard_event_id'] = str(returned_yard_event_id)
                            details['pick_event_id'] = event_id
                            details['pick_synced_unknown'] = not bool(synced_container_number)
                        elif synced_event_state == 'CONTAINER_DROPPED':
                            details['drop_yard_event_id'] = str(returned_yard_event_id)
                            details['drop_event_id'] = event_id
                            details['drop_synced_unknown'] = not bool(synced_container_number)
                            if backfill_pick_yard_event_id and backfill_succeeded:
                                details['pick_synced_unknown'] = False
                        operation.details = details
                if success:
                    logging.getLogger('rst').info(f"[SYNC] Event {event_id[:8]}... synced successfully.")
                elif self.endpoint:
                    logging.getLogger('rst').warning(f"[SYNC] Event {event_id[:8]}... sync attempt {attempt} failed ({row.state}).")
        self.last_success = success
        return True
