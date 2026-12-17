"""Durable event and outbox schema. Delivery worker follows in phase 3."""
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("events", sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("rst_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("source_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False))
    op.create_index("ix_events_rst_id", "events", ["rst_id"])
    op.create_table("outbox", sa.Column("event_id", sa.String(36), sa.ForeignKey("events.id"), primary_key=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.CheckConstraint("state IN ('PENDING','IN_PROGRESS','SYNCED','RETRY_WAIT','FAILED_REQUIRES_ATTENTION')", name="delivery_state"))
    op.create_index("ix_outbox_state", "outbox", ["state"])


def downgrade():
    raise RuntimeError("Destructive downgrade disabled; restore a verified backup instead")
