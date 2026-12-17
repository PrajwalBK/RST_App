import hashlib
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from backend.core.events import ingest, utcnow
from backend.core.persistence import CaptureJob, CameraCycle, Machine, Operation, Event
from backend.schemas import Observation, SensorReading
from backend.services.capture_coordinator import CaptureCoordinator
from backend.services.gps import RTKRover
from backend.services.sig200 import SIG200UC30
from backend.services.ocr import OCRService, simulate_capture, merge_identity
from backend.services.runtime import Runtime


def distance(engine, settings, mm, **extra):
    ingest(engine, Observation(source='sim-uc30', kind='sensor', payload=dict(
        SensorReading(model='fixture', value=mm, unit='mm').model_dump(), **extra)), settings.rst_id)


def initialize(engine, settings):
    settings.simulator_enabled = True
    settings.automatic_capture_enabled = True
    runtime = Runtime(engine, settings)
    runtime.state.recover()
    return runtime


def test_sig200_documented_request_and_signed_scale(system):
    _, settings = system
    settings.sig200_endpoint = 'http://sig200.test'
    settings.sig200_port = 2
    settings.uc30_scale_mm = 1
    settings.uc30_expected_scale_byte = -3
    def respond(request):
        assert request.method == 'POST'
        assert request.url.path == '/iolink/sickv1/readPort'
        assert json.loads(request.content) == {'header': {'portNumber': 1}, 'data': {'processData': 'in'}}
        return httpx.Response(200, json={'header': {'status': 0},
            'data': {'isValid': True, 'processDataIn': [5, 220, 253, 0]}})
    observation = SIG200UC30(settings, httpx.MockTransport(respond)).read()
    assert observation.payload['value'] == 1500
    assert observation.simulated is False


@pytest.mark.parametrize('data', [
    {'isValid': False, 'processDataIn': [5, 220, 253, 0]},
    {'isValid': True, 'processDataIn': [5, 220]},
    {'isValid': True, 'processDataIn': [255, 255, 253, 0]},
    {'isValid': True, 'processDataIn': [5, 220, 0, 0]},
])
def test_sig200_invalid_samples_cannot_trigger(system, data):
    _, settings = system
    settings.sig200_endpoint = 'http://sig200.test'
    settings.uc30_scale_mm, settings.uc30_expected_scale_byte = 1, -3
    observation = SIG200UC30(settings, httpx.MockTransport(lambda _: httpx.Response(200,
        json={'header': {'status': 0}, 'data': data}))).read()
    assert observation.payload['quality'] == 'invalid'
    assert observation.payload['value'] is None


def rover_sample(**changes):
    return dict({'last_position_utc': utcnow().isoformat(), 'latitude': 19.1, 'longitude': 72.9,
        'horizontal_accuracy_m': .02, 'correction_age_s': 1, 'serial_connected': True,
        'ntrip_connected': True, 'carrier_solution': 2, 'precision_ready': True,
        'satellites_used': 20, 'speed_kmh': 3.6, 'heading': 90}, **changes)


@pytest.mark.parametrize('changes,valid', [({}, True), ({'carrier_solution': 1}, False),
    ({'last_position_utc': (utcnow() - timedelta(minutes=1)).isoformat()}, False),
    ({'ntrip_connected': False}, False), ({'horizontal_accuracy_m': .5}, False),
    ({'correction_age_s': -1}, False)])
def test_rtk_precision_gate(system, changes, valid):
    engine, settings = system
    settings.rtk_endpoint = 'http://rover.test'
    observation = RTKRover(settings, httpx.MockTransport(lambda _: httpx.Response(200,
        json=rover_sample(**changes)))).read()
    assert observation.payload['precision_ready'] is valid
    assert observation.simulated is False
    ingest(engine, observation, settings.rst_id)


def test_rtk_disconnect_does_not_fabricate_coordinates(system):
    engine, settings = system
    settings.rtk_endpoint = 'http://rover.test'
    def offline(request):
        raise httpx.ConnectError('offline')
    reading = RTKRover(settings, httpx.MockTransport(offline)).read()
    assert reading.payload['latitude'] is None
    assert reading.payload['connected'] is False
    ingest(engine, reading, settings.rst_id)


def test_approach_crossings_restart_and_rearm(system):
    engine, settings = system
    runtime = initialize(engine, settings)
    for mm in [2000, 1500, 1490, 1510, 1490]:
        distance(engine, settings, mm)
        runtime.cameras.step()
    # Re-creating the coordinator preserves the already-triggered approach.
    CaptureCoordinator(engine, settings).step()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CaptureJob)) == 2
    for mm in [1100, 700]:
        distance(engine, settings, mm)
        runtime.cameras.step()
    with Session(engine) as session:
        jobs = session.scalars(select(CaptureJob)).all()
        assert len(jobs) == 6
        assert len({job.batch_id for job in jobs}) == 1
    distance(engine, settings, 2000)
    runtime.cameras.step()
    distance(engine, settings, 1500)
    runtime.cameras.step()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CaptureJob)) == 8


def test_sensor_failure_disarms_until_clear_view(system):
    engine, settings = system
    runtime = initialize(engine, settings)
    for mm, extra in [(2000, {}), (1500, {'connected': False}), (1400, {})]:
        distance(engine, settings, mm, **extra)
        runtime.cameras.step()
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(CaptureJob)) == 0


def test_pick_associates_approach_and_drop_preserves_identity(system):
    engine, settings = system
    runtime = initialize(engine, settings)
    runtime.state.debounce = 0
    for mm in [2000, 1500]:
        distance(engine, settings, mm)
        runtime.cameras.step()
    runtime.ocr.step()
    runtime.ocr.step()
    runtime.sensors[0].distance_mm = 1500
    runtime.evidence.loaded = True
    runtime.sensor_tick()
    runtime.state.step()
    runtime.state.step()
    runtime.cameras.step()
    with Session(engine) as session:
        operation = session.scalars(select(Operation)).one()
        operation_id = operation.id
        assert operation.details['container_number'] == 'CSQU3054383'
        jobs = session.scalars(select(CaptureJob)).all()
        assert len(jobs) == 4
        assert all(job.operation_id == operation_id for job in jobs)
    # Lowering the loaded container must not create new approach requests.
    distance(engine, settings, 2000)
    runtime.cameras.step()
    distance(engine, settings, 1500)
    runtime.cameras.step()
    runtime.evidence.loaded = False
    runtime.sensor_tick()
    runtime.state.step()
    runtime.state.step()
    runtime.cameras.step()
    runtime.cameras.step()
    with Session(engine) as session:
        operation = session.get(Operation, operation_id)
        assert operation.state == 'CONTAINER_DROPPED'
        assert operation.details['container_number'] == 'CSQU3054383'
        assert session.scalar(select(func.count()).select_from(CaptureJob)) == 6


def test_camera_disagreement_never_overwrites_pick_identity():
    operation = Operation(details={'container_number': 'CSQU3054383'})
    merge_identity(operation, 'drop-event', 'OTHER123456', .99, 'drop', 'RECOGNIZED')
    assert operation.details['container_number'] == 'CSQU3054383'
    assert operation.details['identity_status'] == 'CONFLICT_REQUIRES_REVIEW'
    merge_identity(operation, 'unreadable-event', None, 0, 'drop', 'REVIEW_REQUIRED')
    assert operation.details['container_number'] == 'CSQU3054383'


def test_real_result_requires_matching_image_and_moves_task(system):
    engine, settings = system
    from backend.services.camera import task_directory, write_metadata
    job_id = str(uuid4())
    directory = task_directory(settings.data_dir, job_id)
    simulate_capture(directory / 'snapshot.png')  # Fixture image only; real capture is separately mocked.
    write_metadata(directory, {'task_id': job_id, 'simulated': False})
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='front', capture_mode='rtsp', fail_recognition=False,
            status='WAITING_FOR_OCR', attempts=1, created_at=utcnow()))
    service = OCRService(engine, settings)
    result = {'checksum': '0' * 64, 'container_number': 'CSQU3054383', 'confidence': .99}
    with pytest.raises(ValueError):
        service.accept_result(job_id, result)
    assert directory.exists()
    result['checksum'] = hashlib.sha256((directory / 'snapshot.png').read_bytes()).hexdigest()
    assert service.accept_result(job_id, result) == 'RECOGNIZED'
    assert not directory.exists()
    with Session(engine) as session:
        assert session.get(CaptureJob, job_id).status == 'COMPLETE'
        assert session.get(Event, job_id).payload['simulated'] is False


def test_capture_expired_window_does_not_take_late_image(system):
    engine, settings = system
    job_id = str(uuid4())
    with Session(engine) as session, session.begin():
        session.add(CaptureJob(id=job_id, camera_id='SIM', phase='approach', fail_recognition=False,
            status='PENDING', attempts=0, created_at=utcnow() - timedelta(seconds=10)))
    OCRService(engine, settings).step()
    with Session(engine) as session:
        assert session.get(CaptureJob, job_id).error == 'CaptureWindowExpired'


def test_physical_evidence_is_not_simulated_and_requires_valid_signal(system):
    from backend.services.sig200 import SIG200Evidence
    from backend.services.state_engine import StateEngine
    engine, settings = system
    settings.sig200_endpoint = 'http://sig200.test'
    settings.sig200_evidence_offsets = {'valid': 7, 'locked': 8, 'load_kg': 9}
    values = {7: 1, 8: 1, 9: 12000}
    def respond(request):
        assert request.url.path == '/api/crown/ac/GetRestDataOut'
        return httpx.Response(200, json={'header': {'status': 0},
            'data': {'Value': values[json.loads(request.content)['data']['Offset']]}})
    adapter = SIG200Evidence(settings, httpx.MockTransport(respond))
    state = StateEngine(engine, settings.rst_id, debounce=0,
        sources=('physical-lock', 'physical-load'), simulated=False)
    state.recover()
    for reading in adapter.read_all():
        assert reading.simulated is False
        ingest(engine, reading, settings.rst_id)
    state.step()
    state.step()
    with Session(engine) as session:
        assert session.scalars(select(Operation)).one().details['pick_evidence']['simulated'] is False
    values[7] = 0
    for reading in adapter.read_all():
        ingest(engine, reading, settings.rst_id)
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'SENSOR_FAULT'
        assert session.get(Machine, settings.rst_id).operation_id is not None


def test_uc30_only_pick_and_drop_hysteresis(system):
    from backend.services.state_engine import StateEngine
    engine, settings = system
    state = StateEngine(
        engine,
        settings.rst_id,
        debounce=0,
        sources=('uc30',),
        simulated=False,
        pick_distance_mm=800,
        drop_distance_mm=1800,
    )
    state.recover()

    def push_uc30(mm: int):
        ingest(
            engine,
            Observation(
                source='uc30',
                kind='sensor',
                simulated=False,
                payload=SensorReading(
                    model='UC30-21416B', value=mm, unit='mm', connected=True, quality='valid'
                ).model_dump(),
            ),
            settings.rst_id,
        )

    # 1. Spreader empty at 2000 mm -> IDLE
    push_uc30(2000)
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'IDLE'

    # 2. Spreader approaches in hysteresis deadband (1100 mm) -> still IDLE
    push_uc30(1100)
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'IDLE'

    # 3. Spreader engages container roof at 650 mm (<= 800 mm) -> CONTAINER_PICKED
    push_uc30(650)
    state.step()
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_PICKED'
        op = session.scalars(select(Operation)).one()
        assert op.state == 'CONTAINER_PICKED'
        assert op.details['pick_evidence']['sensor_mode'] == 'uc30_ultrasonic_distance'
        assert op.details['pick_evidence']['distance_mm'] == 650

    # 4. Vibration / deadband bounce to 1200 mm (between 800 and 1800 mm) -> stays CONTAINER_PICKED
    push_uc30(1200)
    state.step()
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_PICKED'

    # 5. Spreader releases and rises to 1950 mm (>= 1800 mm) -> CONTAINER_DROPPED
    push_uc30(1950)
    state.step()
    state.step()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_DROPPED'
        op = session.scalars(select(Operation)).one()
        assert op.state == 'CONTAINER_DROPPED'
        assert op.details['drop_evidence']['distance_mm'] == 1950


def test_sensor_and_gps_disconnect_and_auto_reconnect(system):
    from backend.services.state_engine import StateEngine

    engine, settings = system
    settings.sig200_endpoint = 'http://sig200.test'
    settings.uc30_scale_mm = 1.0
    settings.uc30_expected_scale_byte = 0
    settings.rtk_endpoint = 'http://rover.test'

    uc30_state = {'online': True, 'mm': 2000}
    gps_state = {'online': True}

    def sig200_handler(request):
        if not uc30_state['online']:
            raise httpx.ConnectError('SIG200 offline')
        mm = uc30_state['mm']
        return httpx.Response(
            200,
            json={
                'header': {'status': 0},
                'data': {'isValid': True, 'processDataIn': [(mm >> 8) & 0xFF, mm & 0xFF, 0, 0]},
            },
        )

    def gps_handler(request):
        if not gps_state['online']:
            raise httpx.ConnectError('RTK Rover offline')
        return httpx.Response(200, json=rover_sample())

    uc30 = SIG200UC30(settings, httpx.MockTransport(sig200_handler))
    gps = RTKRover(settings, httpx.MockTransport(gps_handler))
    state = StateEngine(
        engine,
        settings.rst_id,
        debounce=0,
        sources=('uc30',),
        simulated=False,
        pick_distance_mm=800,
        drop_distance_mm=1800,
    )
    state.recover()

    def tick_all():
        obs = uc30.read()
        ingest(engine, obs, settings.rst_id)
        gps_obs = gps.read()
        ingest(engine, gps_obs, settings.rst_id)
        state.step()
        return obs, gps_obs

    # 1. Online initially at 2000 mm -> IDLE, GPS precision_ready=True
    obs, gps_obs = tick_all()
    assert obs.payload['connected'] is True and obs.payload['value'] == 2000
    assert gps_obs.payload['connected'] is True and gps_obs.payload['precision_ready'] is True
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'IDLE'

    # 2. Both UC30 and RTK GPS disconnect -> SENSOR_FAULT and GPS offline
    uc30_state['online'] = False
    gps_state['online'] = False
    obs, gps_obs = tick_all()
    assert obs.payload['connected'] is False and obs.payload['quality'] == 'invalid'
    assert gps_obs.payload['connected'] is False and gps_obs.payload['precision_ready'] is False
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'SENSOR_FAULT'

    # 3. Both reconnect in real time (at 1200 mm deadband) -> automatically restores IDLE
    uc30_state['online'] = True
    uc30_state['mm'] = 1200
    gps_state['online'] = True
    obs, gps_obs = tick_all()
    assert obs.payload['connected'] is True and obs.payload['value'] == 1200
    assert gps_obs.payload['connected'] is True and gps_obs.payload['precision_ready'] is True
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'IDLE'

    # 4. PICK at 650 mm, disconnect mid-carry -> SENSOR_FAULT, then reconnect -> restores CONTAINER_PICKED
    uc30_state['mm'] = 650
    tick_all()
    tick_all()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_PICKED'

    uc30_state['online'] = False
    tick_all()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'SENSOR_FAULT'

    uc30_state['online'] = True
    uc30_state['mm'] = 1100
    tick_all()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_PICKED'

    # 5. Subsequent DROP at 1950 mm succeeds automatically without manual intervention
    uc30_state['mm'] = 1950
    tick_all()
    tick_all()
    with Session(engine) as session:
        assert session.get(Machine, settings.rst_id).state == 'CONTAINER_DROPPED'
        assert session.scalars(select(Operation)).one().state == 'CONTAINER_DROPPED'


def test_fleet_heartbeat_collection_and_reporting(system):
    _, settings = system
    from fastapi.testclient import TestClient
    from backend.main import create_app

    app = create_app(settings)
    headers = {'Authorization': f'Bearer {settings.api_token.get_secret_value()}'}
    with TestClient(app) as client:
        hb = client.get('/api/heartbeat', headers=headers)
        assert hb.status_code == 200
        hb_data = hb.json()
        assert hb_data['rst_id'] == settings.rst_id
        assert 'git_commit' in hb_data
        assert 'machine' in hb_data

        for idx in range(1, 6):
            box_payload = dict(hb_data, rst_id=f'RST-0{idx}', device_id=f'EDGE-STACKER-0{idx}')
            res = client.post('/api/fleet/heartbeat', json=box_payload, headers=headers)
            assert res.status_code == 200
            assert res.json()['rst_id'] == f'RST-0{idx}'

        fleet = client.get('/api/fleet', headers=headers)
        assert fleet.status_code == 200
        fleet_data = fleet.json()
        assert fleet_data['count'] == 5
        assert [item['rst_id'] for item in fleet_data['items']] == ['RST-01', 'RST-02', 'RST-03', 'RST-04', 'RST-05']
        assert all(item['online'] is True for item in fleet_data['items'])
