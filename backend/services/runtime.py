import asyncio
import functools
import json
import logging
import shutil
import subprocess
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
import httpx
import psutil
from sqlalchemy import select, func


def _resolve_git_commit():
    try:
        return subprocess.check_output(['git', 'rev-parse', '--short', 'HEAD'], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
    except Exception:
        return 'unknown'


async def _to_thread(func, *args):
    if hasattr(asyncio, 'to_thread'):
        return await asyncio.to_thread(func, *args)
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(func, *args))
from sqlalchemy.orm import Session
from backend.core.events import ingest, serialize, aware, utcnow
from backend.core.persistence import Event, Outbox, Machine, Operation, CaptureJob, LatestObservation
from backend.services.sick import SimulatedUC30, SimulatedIME12, SimulatedEvidence
from backend.services.gps import SimulatedGPS, RTKRover, SerialNMEAGPS
from backend.services.inclinometer import SICKInclinometerCAN
from backend.services.sig200 import SIG200UC30, SIG200Evidence, SIG200BootpResponder
from backend.services.capture_coordinator import CaptureCoordinator
from backend.services.camera import warm_rtsp_streams
from backend.services.state_engine import StateEngine
from backend.services.ocr import OCRService
from backend.services.synchronization import Synchronizer


class Runtime:
    def __init__(self, engine, settings):
        self.engine, self.settings = engine, settings
        self.paused = set()
        self.health = {}
        self.tasks = []
        self.git_commit = _resolve_git_commit()
        self.fleet = {}
        self.evidence = SimulatedEvidence()
        self.bootp_responder = SIG200BootpResponder(target_ip=urlparse(settings.sig200_endpoint).hostname or '192.168.0.1') if settings.sig200_endpoint else None
        self.sensors = [SIG200UC30(settings)] if settings.sig200_endpoint else [SimulatedUC30(), SimulatedIME12()]
        if settings.rtk_endpoint.startswith('serial://'):
            self.gps = SerialNMEAGPS(settings)
        elif settings.rtk_endpoint:
            self.gps = RTKRover(settings)
        else:
            self.gps = SimulatedGPS()
        self.inclinometer = SICKInclinometerCAN(settings) if getattr(settings, 'inclinometer_can_interface', '') else None
        self.cameras = CaptureCoordinator(engine, settings)
        tier_kwargs = dict(
            tier1_altitude_m=getattr(settings, 'tier1_altitude_m', None),
            tier_height_m=getattr(settings, 'tier_height_m', 2.70),
            max_tier=getattr(settings, 'max_tier', 5),
            inclinometer_tier_angles_deg=getattr(settings, 'inclinometer_tier_angles_deg', (12.0, 22.0, 32.0, 42.0)),
        )
        self.state = StateEngine(engine, settings.rst_id, settings.freshness_seconds, settings.state_debounce_seconds,
            settings.simulated_pick_load, settings.simulated_drop_load, **tier_kwargs)
        if settings.sig200_evidence_offsets:
            self.evidence = SIG200Evidence(settings)
            self.state = StateEngine(engine, settings.rst_id, settings.freshness_seconds,
                settings.state_debounce_seconds, settings.pick_load_kg, settings.drop_load_kg,
                sources=('physical-lock', 'physical-load'), simulated=False, **tier_kwargs)
        elif settings.sig200_endpoint:
            self.state = StateEngine(
                engine,
                settings.rst_id,
                settings.freshness_seconds,
                settings.state_debounce_seconds,
                sources=('uc30',),
                simulated=False,
                pick_distance_mm=getattr(settings, 'pick_distance_mm', 800),
                drop_distance_mm=getattr(settings, 'drop_distance_mm', 1800),
                **tier_kwargs,
            )
        self.ocr = OCRService(engine, settings)
        self.sync = Synchronizer(
            engine,
            settings.sync_endpoint,
            settings.sync_token.get_secret_value(),
            settings.data_dir,
            device_id=getattr(settings, 'device_id', 'EDGE-STACKER-01'),
            sensor_id=getattr(settings, 'sensor_id', 'US-STACKER-01'),
            username=getattr(settings, 'sync_username', ''),
            password=settings.sync_password.get_secret_value() if getattr(settings, 'sync_password', None) else '',
            auth_url=getattr(settings, 'sync_auth_url', ''),
        )

    def sensor_tick(self):
        readings = [sensor.read() for sensor in self.sensors]
        if self.settings.simulator_enabled or self.settings.sig200_evidence_offsets:
            readings += self.evidence.read_all()
        for reading in readings:
            ingest(self.engine, reading, self.settings.rst_id)
        details = ", ".join(
            f"{r.source}={r.payload.get('value')} {r.payload.get('unit','')}".strip()
            if r.payload.get('connected')
            else f"{r.source}=DISCONNECTED ({r.payload.get('error', 'invalid')})"
            for r in readings
        )
        logging.getLogger('rst').info(f"[SENSORS] {details}")
        if self.settings.sig200_endpoint or self.settings.sig200_evidence_offsets:
            self.state.step()
        self.cameras.step()
        self.ocr.pre_capture_pending()
        return all(reading.payload.get('connected') and reading.payload.get('quality') == 'valid' for reading in readings)

    def gps_tick(self):
        reading = self.gps.read()
        ingest(self.engine, reading, self.settings.rst_id)
        p = reading.payload
        logging.getLogger('rst').info('[GPS] connected=%s precision=%s', p.get('connected'), p.get('precision_ready'))
        return p.get('connected', False) and p.get('quality', 'valid') == 'valid'

    def inclinometer_tick(self):
        if self.inclinometer is None:
            return True
        reading = self.inclinometer.read()
        ingest(self.engine, reading, self.settings.rst_id)
        p = reading.payload
        return p.get('connected', False) and p.get('quality', 'valid') == 'valid'

    async def loop(self, name, action, interval):
        state = self.health[name] = {'status': 'starting', 'last_progress': None, 'errors': 0, 'consecutive_errors': 0, 'last_error': None}
        while True:
            state['heartbeat'] = utcnow().isoformat()
            if name in self.paused:
                state['status'] = 'paused'
                await asyncio.sleep(interval)
                continue
            try:
                valid = await _to_thread(action)
                state.update(status='degraded' if valid is False else 'healthy', last_progress=utcnow().isoformat(),
                    last_error='InvalidOrDisconnectedReading' if valid is False else None, consecutive_errors=0)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                state['errors'] += 1
                state['consecutive_errors'] += 1
                state.update(status='degraded', last_error=type(error).__name__)
                logging.getLogger('rst').exception('Service iteration failed: %s', name)
            await asyncio.sleep(max(interval, min(5, 2 ** min(state['consecutive_errors'], 3))) if state['consecutive_errors'] else interval)

    async def start(self):
        # Readiness failure must not crash liveness. Recovery retries after dependency return.
        async def boot():
            while True:
                try:
                    await _to_thread(self.state.recover)
                    await _to_thread(self.ocr.recover)
                    await _to_thread(self.ocr.warmup)
                    if self.settings.camera_mode == 'rtsp' and self.settings.camera_urls:
                        warm_rtsp_streams([u.get_secret_value() for u in self.settings.camera_urls.values()])
                    break
                except Exception:
                    self.health['startup'] = {'status': 'waiting_for_database'}
                    await asyncio.sleep(5)
            self.health.pop('startup', None)
            work = [('synchronization', self.sync.batch, 0.5)] if self.settings.sync_endpoint else []
            if self.settings.camera_mode == 'rtsp':
                work += [('ocr', self.ocr.batch, 0.2)]
            if self.settings.sig200_endpoint:
                work += [('sick', self.sensor_tick, self.settings.device_poll_interval)]
                if self.bootp_responder is not None:
                    work += [('sig200_bootp', self.bootp_responder.step, 0.5)]
            if self.settings.rtk_endpoint:
                gps_interval = max(1.0, self.settings.device_poll_interval) if self.settings.rtk_endpoint.startswith('serial://') else self.settings.device_poll_interval
                work += [('gps', self.gps_tick, gps_interval)]
            if self.inclinometer is not None:
                work += [('inclinometer', self.inclinometer_tick, max(0.5, self.settings.device_poll_interval))]
            if self.settings.simulator_enabled:
                work += [('sick', self.sensor_tick, self.settings.poll_interval),
                         ('gps', self.gps_tick, self.settings.poll_interval),
                         ('state_engine', self.state.step, 1), ('ocr', self.ocr.step, 1)]
            if getattr(self.settings, 'heartbeat_endpoint', ''):
                work += [('heartbeat', self.heartbeat_tick, getattr(self.settings, 'heartbeat_interval_seconds', 60))]
            for name, action, interval in work:
                logging.getLogger('rst').info(f"[SERVICE] Started service task: {name} (interval={interval}s)")
                self.tasks.append(asyncio.create_task(self.loop(name, action, interval)))
        self.tasks.append(asyncio.create_task(boot()))
        self.tasks.append(asyncio.create_task(self.monitor()))

    async def monitor(self):
        while True:
            now = utcnow()
            for name, state in list(self.health.items()):
                heartbeat = state.get('heartbeat')
                if heartbeat and (now - datetime.fromisoformat(heartbeat)).total_seconds() > 45:
                    state['status'] = 'stalled'
                    state['last_error'] = 'Progress deadline exceeded'
            await asyncio.sleep(5)

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def snapshot(self):
        now = utcnow()
        with Session(self.engine) as session:
            latest = {}
            # Bounded recent window; source sorting prevents out-of-order GPS from replacing the newest fix.
            rows = session.scalars(select(Event).where(Event.rst_id == self.settings.rst_id,
                Event.kind.in_(['transition', 'ocr', 'audit'])).order_by(Event.source_time.desc()).limit(20)).all()
            for row in session.scalars(select(Event).join(LatestObservation, LatestObservation.event_id == Event.id).where(
                    LatestObservation.rst_id == self.settings.rst_id).order_by(Event.source_time.desc())):
                latest[(row.kind, row.payload['source'])] = row
            sensors, gps = [], None
            for (kind, source), row in latest.items():
                item = serialize(row)
                age = max(0, (now - aware(row.source_time)).total_seconds())
                item['age_seconds'] = round(age, 1)
                item['fresh'] = age <= self.settings.freshness_seconds and row.payload.get('connected', False) and row.payload.get('quality', 'valid') == 'valid'
                if kind == 'sensor':
                    sensors.append(item)
                elif gps is None:
                    gps = item
            machine = session.get(Machine, self.settings.rst_id)
            counts = dict(session.execute(select(Outbox.state, func.count()).group_by(Outbox.state)).all())
            jobs = session.scalar(select(func.count()).select_from(CaptureJob).where(CaptureJob.status != 'COMPLETE'))
            return {'sensors': sensors, 'gps': gps, 'machine': {'state': machine.state if machine else 'UNAVAILABLE',
                'operation_id': machine.operation_id if machine else None}, 'services': dict(self.health),
                'outbox': counts, 'pending_captures': jobs, 'simulator_enabled': self.settings.simulator_enabled,
                'automatic_capture_enabled': self.settings.automatic_capture_enabled,
                'physical_pick_drop': 'configured_uncommissioned' if self.settings.sig200_evidence_offsets else 'not_configured',
                'synchronization': 'configured' if self.settings.sync_endpoint else 'not_configured',
                'recent_events': [serialize(row) for row in rows if row.kind in ('transition', 'ocr', 'audit')][:20],
                'ocr_worker': {'restart_count': self.ocr.worker.restarts, 'last_error': self.ocr.worker.last_error,
                    'last_progress': self.ocr.worker.last_progress}}

    def _recent_log_errors(self, limit=5):
        log_file = self.settings.log_dir / 'api.jsonl'
        if not log_file.is_file():
            return []
        try:
            lines = log_file.read_text(encoding='utf-8', errors='replace').splitlines()[-200:]
            errors = []
            for raw in reversed(lines):
                try:
                    entry = json.loads(raw)
                except Exception:
                    continue
                if entry.get('level') in ('WARNING', 'ERROR', 'CRITICAL'):
                    errors.append({'timestamp': entry.get('timestamp'), 'level': entry.get('level'), 'message': entry.get('message')})
                    if len(errors) >= limit:
                        break
            return errors
        except Exception:
            return []

    def build_heartbeat(self):
        snap = self.snapshot()
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
            disk_free = shutil.disk_usage(self.settings.data_dir).free
        except Exception:
            disk_free = 0
        return {
            'rst_id': self.settings.rst_id,
            'device_id': getattr(self.settings, 'device_id', 'EDGE-STACKER-01'),
            'timestamp': utcnow().isoformat(),
            'git_commit': self.git_commit,
            'machine': snap['machine'],
            'sensors': [
                {
                    'source': s.get('payload', {}).get('source', s.get('source')),
                    'value': s.get('payload', {}).get('value'),
                    'unit': s.get('payload', {}).get('unit'),
                    'connected': s.get('payload', {}).get('connected'),
                    'fresh': s.get('fresh'),
                    'age_seconds': s.get('age_seconds'),
                }
                for s in snap.get('sensors', [])
            ],
            'gps': {
                'connected': snap['gps']['payload'].get('connected') if snap.get('gps') else False,
                'fresh': snap['gps'].get('fresh') if snap.get('gps') else False,
                'latitude': snap['gps']['payload'].get('latitude') if snap.get('gps') else None,
                'longitude': snap['gps']['payload'].get('longitude') if snap.get('gps') else None,
                'satellites': snap['gps']['payload'].get('satellites') if snap.get('gps') else 0,
            } if snap.get('gps') else None,
            'ocr_worker': snap['ocr_worker'],
            'outbox': snap['outbox'],
            'pending_captures': snap['pending_captures'],
            'services': snap['services'],
            'disk_free_bytes': disk_free,
            'cpu_percent': psutil.cpu_percent(),
            'memory_percent': psutil.virtual_memory().percent,
            'recent_errors': self._recent_log_errors(),
        }

    def heartbeat_tick(self):
        payload = self.build_heartbeat()
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
            (self.settings.data_dir / 'heartbeat.json').write_text(json.dumps(payload, indent=2), encoding='utf-8')
        except Exception:
            pass
        endpoint = getattr(self.settings, 'heartbeat_endpoint', '')
        if not endpoint:
            return True
        token = self.settings.sync_token.get_secret_value() or self.settings.api_token.get_secret_value()
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            resp = client.post(endpoint, json=payload, headers=headers)
            resp.raise_for_status()
        return True

    def record_fleet_heartbeat(self, payload: dict):
        rst_id = str(payload.get('rst_id') or '').strip()
        if not rst_id:
            raise ValueError('Missing rst_id in heartbeat payload')
        fleet_file = self.settings.data_dir / 'fleet_status.json'
        if not self.fleet and fleet_file.is_file():
            try:
                self.fleet = json.loads(fleet_file.read_text(encoding='utf-8'))
            except Exception:
                self.fleet = {}
        entry = dict(payload, received_at=utcnow().isoformat())
        self.fleet[rst_id] = entry
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
            fleet_file.write_text(json.dumps(self.fleet, indent=2), encoding='utf-8')
        except Exception:
            pass
        return entry

    def fleet_snapshot(self):
        fleet_file = self.settings.data_dir / 'fleet_status.json'
        if not self.fleet and fleet_file.is_file():
            try:
                self.fleet = json.loads(fleet_file.read_text(encoding='utf-8'))
            except Exception:
                self.fleet = {}
        now = utcnow()
        items = []
        for rst_id, entry in sorted(self.fleet.items()):
            rec = entry.get('received_at') or entry.get('timestamp')
            age = None
            if rec:
                try:
                    age = round(max(0.0, (now - aware(datetime.fromisoformat(rec.replace('Z', '+00:00')))).total_seconds()), 1)
                except Exception:
                    age = None
            online = age is not None and age <= max(180.0, getattr(self.settings, 'heartbeat_interval_seconds', 60) * 3)
            items.append(dict(entry, age_seconds=age, online=online))
        return {'count': len(items), 'items': items}
