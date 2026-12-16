"""Internal loans and departmental issues."""
from alembic import op
import sqlalchemy as sa
from backend.migrations.migration_helpers import table_exists, refuse_unsafe_downgrade

revision = "ac2100000001"
down_revision = "ac2000000001"
branch_labels = depends_on = None


def upgrade():
    if not table_exists("internal_issue"):
        op.create_table(
            "internal_issue",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("drug_id", sa.Integer, sa.ForeignKey("drug.id"), nullable=False),
            sa.Column("nurse_id", sa.Integer, sa.ForeignKey("user.id"), nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("department", sa.String(80), nullable=False),
            sa.Column("recipient", sa.String(80), nullable=False),
            sa.Column("kind", sa.String(12), nullable=False),
            sa.Column("quantity", sa.Integer, nullable=False),
            sa.Column("returned", sa.Integer, nullable=False),
            sa.Column("consumed", sa.Integer, nullable=False),
            sa.Column("unit_cost", sa.Double, nullable=False),
        )


def downgrade():
    refuse_unsafe_downgrade(revision)
