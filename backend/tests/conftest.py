import pytest
from alembic import command
from alembic.config import Config
from backend.core.config import Settings
from backend.core.persistence import build_engine


@pytest.fixture
def system(tmp_path, monkeypatch):
    values = {'RST_ENVIRONMENT': 'development', 'RST_DATABASE_URL': f'sqlite:///{tmp_path / "rst.db"}',
              'RST_API_TOKEN': 'reader-' + 'r' * 40, 'RST_ADMIN_TOKEN': 'admin-' + 'a' * 40,
              'RST_DATA_DIR': str(tmp_path / 'data'), 'RST_LOG_DIR': str(tmp_path / 'logs'),
              'RST_SIMULATOR_ENABLED': 'false'}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings = Settings(_env_file=None)
    settings.data_dir.mkdir()
    command.upgrade(Config('alembic.ini'), 'head')
    engine = build_engine(settings.database_url.get_secret_value())
    yield engine, settings
    engine.dispose()
