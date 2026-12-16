"""Inventory operations ac1200000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1200000001"
down_revision = "ac1100000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("drug", [sa.Column("version", sa.Integer(), nullable=False, server_default="1")])
    add_missing_columns("inventory_record", [sa.Column("request_id", sa.String(64)),
                                            sa.Column("request_hash", sa.String(64))])
    from backend.migrations.migration_helpers import ensure_index
    ensure_index("ix_inventory_record_request_id", "inventory_record", ["request_id"], unique=True)


def downgrade():
    refuse_unsafe_downgrade(revision)
