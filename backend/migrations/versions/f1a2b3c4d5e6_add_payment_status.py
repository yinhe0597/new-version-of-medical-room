"""add payment status for reversible transaction audit

Revision ID: f1a2b3c4d5e6
Revises: a3f2e1c0d4b5
Create Date: 2026-11-29 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

from backend.migrations.migration_helpers import (
    add_missing_columns,
    refuse_unsafe_downgrade,
)


revision = "f1a2b3c4d5e6"
down_revision = "a3f2e1c0d4b5"
branch_labels = None
depends_on = None


def upgrade():
    add_missing_columns(
        "payment",
        [sa.Column("status", sa.String(length=20), nullable=False, server_default="completed")],
    )


def downgrade():
    refuse_unsafe_downgrade(revision)
