"""Inventory operations ac1800000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1800000001"
down_revision = "ac1700000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("drug", [sa.Column("supplier_hold", sa.Integer(), nullable=False, server_default="0")])


def downgrade():
    refuse_unsafe_downgrade(revision)
