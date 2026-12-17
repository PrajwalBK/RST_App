import asyncio
import secrets
import shutil
import psutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from backend.core.config import Settings
from backend.core.logging import configure_logging
from backend.core.persistence import build_engine
from backend.services.runtime import Runtime
from backend.api import router


def create_app(settings: Optional[Settings] = None):
    settings = settings or Settings()
    engine = build_engine(settings.database_url.get_secret_value())
    runtime = Runtime(engine, settings)

    @asynccontextmanager
    async def lifespan(app):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        logger = configure_logging(settings.log_dir)
        logger.info('API starting; simulator=%s SIG200=%s RTK=%s', settings.simulator_enabled,
            bool(settings.sig200_endpoint), bool(settings.rtk_endpoint))
        await runtime.start()
        yield
        await runtime.stop()
        engine.dispose()
        logger.info("API stopped")

    app = FastAPI(title="RST Control & Vision", version="0.1.0", lifespan=lifespan)
    app.state.runtime = runtime
    app.include_router(router(engine, settings, runtime))
    bearer = HTTPBearer(auto_error=False)

    def authorized(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
        tokens = [settings.api_token.get_secret_value()] + ([settings.admin_token.get_secret_value()] if settings.admin_token else [])
        if credentials is None or not any(secrets.compare_digest(credentials.credentials, token) for token in tokens):
            raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})

    def readiness():
        database = False
        schema = False
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                database = True
                schema = connection.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0005"
        except Exception:
            pass  # Expose dependency failure without leaking connection credentials.
        data_usage = shutil.disk_usage(settings.data_dir)
        root_target = settings.log_dir if settings.log_dir.exists() else settings.log_dir.parent
        root_usage = shutil.disk_usage(root_target)
        free = data_usage.free
        root_free = root_usage.free
        ready = database and schema and free >= settings.minimum_free_bytes and root_free >= settings.minimum_free_bytes
        return {"status": "ready" if ready else "unavailable", "database": database,
                "schema_current": schema, "disk_free_bytes": free,
                "data_disk_free_bytes": free,
                "data_disk_used_percent": round(100.0 * data_usage.used / data_usage.total, 1) if data_usage.total else 0.0,
                "root_disk_free_bytes": root_free,
                "root_disk_used_percent": round(100.0 * root_usage.used / root_usage.total, 1) if root_usage.total else 0.0,
                "hardware": "configured_uncommissioned" if settings.sig200_endpoint or settings.rtk_endpoint or settings.camera_mode == 'rtsp' else "not_configured", "environment": settings.environment,
                "cpu_percent": psutil.cpu_percent(), "memory_percent": psutil.virtual_memory().percent,
                "rst_id": settings.rst_id, "device_id": settings.device_id,
                "build_revision": runtime.git_commit,
                "timestamp": datetime.now(timezone.utc).isoformat()}

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready():
        state = readiness()
        return JSONResponse(state, status_code=200 if state["status"] == "ready" else 503)

    @app.get("/api/status", dependencies=[Depends(authorized)])
    def status():
        return readiness()

    @app.api_route('/api/{unmatched:path}', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
    def unknown_api(unmatched: str):
        raise HTTPException(404, 'API endpoint not found')

    return app
