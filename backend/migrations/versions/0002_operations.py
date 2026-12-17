from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = depends_on = None


def upgrade():
    op.create_table('machines', sa.Column('rst_id', sa.String(64), primary_key=True),
        sa.Column('state', sa.String(32), nullable=False), sa.Column('operation_id', sa.String(36)),
        sa.Column('candidate', sa.String(32)), sa.Column('candidate_since', sa.DateTime(timezone=True)),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_table('operations', sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('rst_id', sa.String(64), nullable=False), sa.Column('state', sa.String(32), nullable=False),
        sa.Column('picked_at', sa.DateTime(timezone=True)), sa.Column('dropped_at', sa.DateTime(timezone=True)),
        sa.Column('details', sa.JSON(), nullable=False))
    op.create_index('ix_operations_rst_id', 'operations', ['rst_id'])


def downgrade():
    raise RuntimeError('Destructive downgrade disabled')
