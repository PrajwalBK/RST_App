import time
from fastapi.testclient import TestClient
from backend.main import create_app


def test_reader_cannot_admin_and_admin_action_is_audited(system):
    engine, settings = system
    settings.simulator_enabled = True
    reader = {'Authorization': 'Bearer ' + settings.api_token.get_secret_value()}
    admin = {'Authorization': 'Bearer ' + settings.admin_token.get_secret_value()}
    with TestClient(create_app(settings)) as client:
        assert client.post('/api/simulation/pick', headers=reader).status_code == 403
        assert client.post('/api/simulation/pause-gps', headers=admin).status_code == 200
        assert client.post('/api/simulation/pick', headers=admin).status_code == 429
        history = client.get('/api/events?kind=audit', headers=reader).json()
        assert history['items'][0]['payload']['action'] == 'pause-gps'
        assert client.get('/api/dashboard', headers=reader).status_code == 200





def test_invalid_capture_rejected_and_no_hardware_controls(system):
    _, settings = system
    settings.simulator_enabled = True
    admin = {'Authorization': 'Bearer ' + settings.admin_token.get_secret_value()}
    with TestClient(create_app(settings)) as client:
        assert client.post('/api/captures', headers=admin, json={'request_id': 'bad'}).status_code == 422
        assert client.post('/api/movement', headers=admin).status_code == 404


def test_simulator_disabled_fails_safely(system):
    _, settings = system
    admin = {'Authorization': 'Bearer ' + settings.admin_token.get_secret_value()}
    with TestClient(create_app(settings)) as client:
        assert client.post('/api/simulation/pick', headers=admin).status_code == 409


def test_history_filters_and_low_disk_capture(system):
    from backend.core.events import ingest
    from backend.schemas import Observation
    engine, settings = system
    observation = Observation(source='test-camera', kind='ocr', payload={'status': 'REVIEW_REQUIRED'})
    ingest(engine, observation, settings.rst_id)
    admin = {'Authorization': 'Bearer ' + settings.admin_token.get_secret_value()}
    settings.simulator_enabled = True
    settings.minimum_free_bytes = 10**30
    with TestClient(create_app(settings)) as client:
        assert client.get('/api/events?kind=ocr&status=REVIEW_REQUIRED', headers=admin).json()['total'] == 1
        assert client.get('/api/events?kind=ocr&status=RECOGNIZED', headers=admin).json()['total'] == 0
        assert client.post('/api/captures', headers=admin, json={}).status_code == 507
