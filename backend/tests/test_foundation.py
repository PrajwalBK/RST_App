import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.core.config import Settings
from backend.main import create_app

TOKEN = "test-only-token-abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    values = {"RST_ENVIRONMENT": "development", "RST_API_TOKEN": TOKEN,
              "RST_DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
              "RST_DATA_DIR": str(tmp_path / "data"), "RST_LOG_DIR": str(tmp_path / "logs")}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def test_fail_closed_config():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_token="short", database_url="sqlite://")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_token=TOKEN, database_url="postgresql+psycopg://localhost/rst", hardware_enabled=True)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, api_token=TOKEN, database_url="postgresql+psycopg://localhost/rst", environment="production")


def test_migrations_health_auth_and_disk_alarm(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        assert client.get("/api/status").status_code == 401
        command.upgrade(Config("alembic.ini"), "head")
        command.upgrade(Config("alembic.ini"), "head")
        assert client.get("/health/ready").status_code == 200
        response = client.get("/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.json()["hardware"] == "not_configured"
        settings.minimum_free_bytes = 10**30
        assert client.get("/health/ready").status_code == 503





def test_database_unavailable_does_not_kill_liveness(settings):
    settings.database_url = type(settings.database_url)("postgresql+psycopg://invalid:invalid@127.0.0.1:1/rst")
    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json()["database"] is False
        assert "invalid" not in response.text
