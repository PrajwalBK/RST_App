"""Persist approach grouping and camera provenance across restarts."""
from alembic import op
import sqlalchemy as sa
revision = '0005'
down_revision = '0004'
branch_labels = depends_on = None


def upgrade():
    op.add_column('capture_jobs', sa.Column('batch_id', sa.String(36), nullable=True))
    op.add_column('capture_jobs', sa.Column('phase', sa.String(32), nullable=True))
    op.add_column('capture_jobs', sa.Column('capture_mode', sa.String(16), nullable=True))
    op.create_index('ix_capture_jobs_batch_id', 'capture_jobs', ['batch_id'])
    op.execute("UPDATE capture_jobs SET capture_mode='rtsp' WHERE status='WAITING_FOR_OCR'")
    op.create_table('camera_cycles', sa.Column('rst_id', sa.String(64), primary_key=True),
        sa.Column('details', sa.JSON(), nullable=False))


def downgrade():
    raise RuntimeError('Destructive downgrade disabled')
