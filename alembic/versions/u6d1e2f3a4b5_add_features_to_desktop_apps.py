"""add dynamic features column to desktop_apps

Revision ID: u6d1e2f3a4b5
Revises: t5c0d1e2f3a4
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "u6d1e2f3a4b5"
down_revision = "t5c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "desktop_apps",
        sa.Column(
            "features",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("desktop_apps", "features")
