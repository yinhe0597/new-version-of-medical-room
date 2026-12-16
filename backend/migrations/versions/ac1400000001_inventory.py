"""Inventory operations ac1400000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, ensure_foreign_key, refuse_unsafe_downgrade

revision = "ac1400000001"
down_revision = "ac1300000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("visit", [
        sa.Column("delivery_state", sa.String(16)),
        sa.Column("delivered_at", sa.DateTime()),
        sa.Column("delivered_by", sa.Integer()),
    ])
    ensure_foreign_key("fk_visit_delivered_by", "visit", ["delivered_by"], "user", ["id"])


def downgrade():
    refuse_unsafe_downgrade(revision)
