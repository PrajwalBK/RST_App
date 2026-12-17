from alembic import context
from backend.core.config import Settings
from backend.core.persistence import Base, build_engine

engine = build_engine(Settings().database_url.get_secret_value())
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
