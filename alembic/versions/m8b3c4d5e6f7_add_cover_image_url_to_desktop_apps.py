"""add cover_image_url to desktop_apps

An optional cover image for each published app. Existing apps have none.

Revision ID: m8b3c4d5e6f7
Revises: l7a2b3c4d5e6
Create Date: 2026-12-08 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "m8b3c4d5e6f7"
down_revision = "l7a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "desktop_apps",
        sa.Column("cover_image_url", sa.String(1024), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("desktop_apps", "cover_image_url")
