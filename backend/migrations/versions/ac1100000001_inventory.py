"""Inventory operations ac1100000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1100000001"
down_revision = "f1a2b3c4d5e6"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("inventory_record", [sa.Column("base_delta", sa.Integer()),
                                              sa.Column("sealed_delta", sa.Integer())])
    add_missing_columns("daily_stock_snapshot", [sa.Column("base_units", sa.Integer())])


def downgrade():
    refuse_unsafe_downgrade(revision)
