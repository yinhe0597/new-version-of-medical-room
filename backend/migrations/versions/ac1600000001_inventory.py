"""Inventory operations ac1600000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1600000001"
down_revision = "ac1400000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("drug", [sa.Column("billable", sa.Boolean(), nullable=False, server_default="1")])


def downgrade():
    refuse_unsafe_downgrade(revision)
