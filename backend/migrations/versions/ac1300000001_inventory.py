"""Inventory operations ac1300000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1300000001"
down_revision = "ac1200000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("visit", [sa.Column("hold_until", sa.DateTime())])


def downgrade():
    refuse_unsafe_downgrade(revision)
