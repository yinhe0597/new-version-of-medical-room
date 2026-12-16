"""Inventory operations ac1700000001."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import add_missing_columns, refuse_unsafe_downgrade

revision = "ac1700000001"
down_revision = "ac1600000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("prescription_item", [sa.Column("split_line", sa.Integer())])
    add_missing_columns("drug_stock_group", [
        sa.Column("manufacturer", sa.String(128)),
        sa.Column("dosage_form", sa.String(50)),
    ])


def downgrade():
    refuse_unsafe_downgrade(revision)
