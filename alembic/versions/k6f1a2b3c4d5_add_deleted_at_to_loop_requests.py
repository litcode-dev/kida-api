"""add loop_requests.deleted_at, for requests the requester withdrew

A withdrawn request is hidden from the requester and the admin queue but kept,
so it still counts against the month's free-tier allowance.

Revision ID: k6f1a2b3c4d5
Revises: j5e0f1a2b3c4
Create Date: 2026-12-07 01:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "k6f1a2b3c4d5"
down_revision = "j5e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text(
        "ALTER TABLE loop_requests ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITH TIME ZONE"
    ))


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE loop_requests DROP COLUMN IF EXISTS deleted_at"))
