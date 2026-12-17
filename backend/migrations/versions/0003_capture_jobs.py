from alembic import op
import sqlalchemy as sa
revision = '0003'
down_revision = '0002'
branch_labels = depends_on = None


def upgrade():
    op.create_table('capture_jobs', sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('camera_id', sa.String(64), nullable=False), sa.Column('operation_id', sa.String(36)),
        sa.Column('fail_recognition', sa.Boolean(), nullable=False), sa.Column('status', sa.String(32), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False), sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('error', sa.String(128)))
    op.create_index('ix_capture_jobs_status', 'capture_jobs', ['status'])


def downgrade():
    raise RuntimeError('Destructive downgrade disabled')
