"""Durable latest-value projection, ordered by source time rather than arrival time."""
from alembic import op
import sqlalchemy as sa
revision = '0004'
down_revision = '0003'
branch_labels = depends_on = None


def upgrade():
    op.create_table('latest_observations', sa.Column('rst_id', sa.String(64), primary_key=True),
        sa.Column('kind', sa.String(64), primary_key=True), sa.Column('source', sa.String(64), primary_key=True),
        sa.Column('event_id', sa.String(36), sa.ForeignKey('events.id'), nullable=False),
        sa.Column('source_time', sa.DateTime(timezone=True), nullable=False))
    # ->> and window functions are supported by PostgreSQL 16 and SQLite >=3.38.
    op.execute("""INSERT INTO latest_observations (rst_id, kind, source, event_id, source_time)
        SELECT rst_id, kind, source, id, source_time FROM (
          SELECT rst_id, kind, payload ->> 'source' AS source, id, source_time,
            ROW_NUMBER() OVER (PARTITION BY rst_id, kind, payload ->> 'source' ORDER BY source_time DESC, id) AS position
          FROM events WHERE kind IN ('sensor','gps')
        ) AS ordered_observations WHERE position = 1""")
    op.create_index('ix_events_kind_time', 'events', ['rst_id', 'kind', 'source_time'])


def downgrade():
    raise RuntimeError('Destructive downgrade disabled')
