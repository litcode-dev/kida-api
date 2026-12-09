"""add rich template columns to email_broadcasts

Adds body_html, custom_html, font_family, template, and images to
email_broadcasts using IF NOT EXISTS so both databases that ran the initial
p1e6f7a8b9c0 revision (before these columns were added) and fresh databases
upgrade cleanly.

Revision ID: q2f7a8b9c0d1
Revises: p1e6f7a8b9c0
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op

revision = "q2f7a8b9c0d1"
down_revision = "p1e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE email_broadcasts
            ADD COLUMN IF NOT EXISTS body_html TEXT,
            ADD COLUMN IF NOT EXISTS custom_html TEXT,
            ADD COLUMN IF NOT EXISTS font_family VARCHAR(24) NOT NULL DEFAULT 'sans',
            ADD COLUMN IF NOT EXISTS template JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS images JSONB NOT NULL DEFAULT '[]'::jsonb
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE email_broadcasts
            DROP COLUMN IF EXISTS images,
            DROP COLUMN IF EXISTS template,
            DROP COLUMN IF EXISTS font_family,
            DROP COLUMN IF EXISTS custom_html,
            DROP COLUMN IF EXISTS body_html
        """
    )
