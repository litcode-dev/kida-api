"""add images gallery column to desktop_apps

Revision ID: t5c0d1e2f3a4
Revises: s4b9c0d1e2f3
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "t5c0d1e2f3a4"
down_revision = "s4b9c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "desktop_apps",
        sa.Column(
            "images",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("desktop_apps", "images")
