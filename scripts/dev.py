"""Local simulator launcher. SQLite is a development convenience, never a production fallback."""
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--init-only', action='store_true')
    args = parser.parse_args()
    from dotenv import dotenv_values
    env_file = ROOT / '.env'
    local_file = ROOT / '.env.local'
    target_env = local_file if (not env_file.exists() and local_file.exists()) else env_file
    if not env_file.exists() and not local_file.exists():
        env_file.write_text('\n'.join([
            'RST_ENVIRONMENT=development',
            'RST_DATABASE_URL=sqlite:///data/development.db',
            'RST_API_TOKEN=' + secrets.token_hex(32),
            'RST_ADMIN_TOKEN=' + secrets.token_hex(32),
            'RST_SIMULATOR_ENABLED=false',
            'RST_SIG200_ENDPOINT=http://192.168.0.1',
            'RST_SIG200_PORT=1',
            'RST_UC30_SCALE_MM=1.0',
            'RST_UC30_EXPECTED_SCALE_BYTE=0',
            'RST_PICK_DISTANCE_MM=800',
            'RST_DROP_DISTANCE_MM=1800',
            'RST_APPROACH_DISTANCES_MM=[1500,1100,700]',
            'RST_APPROACH_REARM_MM=1800',
            'RST_STATE_DEBOUNCE_SECONDS=2',
            'RST_DATA_DIR=data', 'RST_LOG_DIR=logs/api',
            'RST_RST_ID=RST-SIM-01',
            'RST_DEVICE_ID=EDGE-STACKER-01',
            'RST_SENSOR_ID=US-STACKER-01',
            'RST_SYNC_ENDPOINT=', 'RST_SYNC_TOKEN=',
        ]) + '\n', encoding='utf-8')
        if os.name != 'nt':
            env_file.chmod(0o600)
    for cfg in (env_file, local_file):
        if cfg.exists():
            for key, value in dotenv_values(cfg).items():
                if value is not None:
                    os.environ[key] = value
    (ROOT / 'data').mkdir(exist_ok=True)
    try:
        from alembic import command
        from alembic.config import Config
        command.upgrade(Config('alembic.ini'), 'head')
    except ModuleNotFoundError:
        from sqlalchemy import text
        from backend.core.config import Settings
        from backend.core.persistence import Base, build_engine
        engine = build_engine(Settings().database_url.get_secret_value())
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
            if conn.execute(text("SELECT COUNT(*) FROM alembic_version")).scalar() == 0:
                conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0005')"))
        engine.dispose()
    if args.init_only:
        print(f'Local configuration initialized: {target_env.name} (credentials not printed).')
        return
    print("=" * 65)
    print(" RST Reach Stacker Telematics & Vision — Headless CLI Mode")
    print(f" API Server running at: http://0.0.0.0:{args.port}")
    print(" Live telemetry & service events stream below in real time.")
    print(" To trigger actions via CLI in another terminal: python scripts/cli.py <command>")
    print(" Press Ctrl+C to stop.")
    print("=" * 65)
    import uvicorn
    uvicorn.run('backend.main:create_app', factory=True, host='0.0.0.0', port=args.port, access_log=True)


if __name__ == '__main__':
    main()
