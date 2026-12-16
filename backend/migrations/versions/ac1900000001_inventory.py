"""Isolated patient returns, outside dispensable stock."""
from alembic import op
import sqlalchemy as sa
from backend.migrations.migration_helpers import table_exists, refuse_unsafe_downgrade

revision = "ac1900000001"
down_revision = "ac1800000001"
branch_labels = depends_on = None


def upgrade():
    if not table_exists("patient_return"):
        op.create_table(
            "patient_return",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("visit_id", sa.Integer, sa.ForeignKey("visit.id"), nullable=False),
            sa.Column("registered_by", sa.Integer, sa.ForeignKey("user.id"), nullable=False),
            sa.Column("registered_at", sa.DateTime, nullable=False),
            sa.Column("reason", sa.String(200), nullable=False),
            sa.Column("items", sa.Text, nullable=False),
            sa.Column("amount_cents", sa.BigInteger, nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("reviewed_by", sa.Integer, sa.ForeignKey("user.id")),
            sa.Column("reviewed_at", sa.DateTime),
            sa.Column("review_note", sa.String(200)),
        )


def downgrade():
    refuse_unsafe_downgrade(revision)
