"""Record actual refunds without rewriting original payments."""
import sqlalchemy as sa
from backend.migrations.migration_helpers import (
    add_missing_columns, ensure_foreign_key, ensure_unique, refuse_unsafe_downgrade,
)

revision = "ac2000000001"
down_revision = "ac1900000001"
branch_labels = depends_on = None


def upgrade():
    add_missing_columns("user", [
        sa.Column("can_confirm_refunds", sa.Boolean(), nullable=False, server_default="0"),
    ])
    add_missing_columns("patient_return", [
        sa.Column("refunded_by", sa.Integer()),
        sa.Column("refunded_at", sa.DateTime()),
        sa.Column("reference", sa.String(96)),
    ])
    ensure_foreign_key("fk_return_refunded_by", "patient_return", ["refunded_by"], "user", ["id"])
    ensure_unique("uq_patient_return_reference", "patient_return", ["reference"])


def downgrade():
    refuse_unsafe_downgrade(revision)
