"""Per-event audit proofs and signed stock reports."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT
from backend.migrations.migration_helpers import table_exists, refuse_unsafe_downgrade

revision = "ac2800000001"
down_revision = "ac2100000001"
branch_labels = depends_on = None


def upgrade():
    if not table_exists("audit_proof"):
        op.create_table("audit_proof",
                        sa.Column("id", sa.Integer, primary_key=True),
                        sa.Column("log_id", sa.Integer, nullable=False, unique=True),
                        sa.Column("recorded_at", sa.DateTime, nullable=False),
                        sa.Column("digest", sa.String(64), nullable=False))
    if not any(i["name"] == "ix_audit_proof_recorded_at" for i in sa.inspect(op.get_bind()).get_indexes("audit_proof")):
        op.create_index("ix_audit_proof_recorded_at", "audit_proof", ["recorded_at"])
    if not table_exists("stock_daily_report"):
        op.create_table("stock_daily_report",
                        sa.Column("id", sa.Integer, primary_key=True),
                        sa.Column("day", sa.Date, nullable=False, unique=True),
                        sa.Column("created_at", sa.DateTime, nullable=False),
                        sa.Column("payload", sa.Text().with_variant(LONGTEXT(), "mysql"), nullable=False),
                        sa.Column("digest", sa.String(64), nullable=False))


def downgrade():
    refuse_unsafe_downgrade(revision)
