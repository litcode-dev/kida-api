"""add email_broadcasts table for drafts and sent broadcast history

Revision ID: p1e6f7a8b9c0
Revises: o0d5e6f7a8b9
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "p1e6f7a8b9c0"
down_revision = "o0d5e6f7a8b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_broadcasts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("subject", sa.String(200), nullable=False, server_default=""),
        sa.Column("heading", sa.String(120), nullable=True),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("body_html", sa.Text(), nullable=True),
        sa.Column("custom_html", sa.Text(), nullable=True),
        sa.Column("font_family", sa.String(24), nullable=False, server_default="sans"),
        sa.Column(
            "template",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("image_url", sa.String(1000), nullable=True),
        sa.Column(
            "images",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("cta_label", sa.String(60), nullable=True),
        sa.Column("cta_url", sa.String(500), nullable=True),
        sa.Column("audience", sa.String(24), nullable=False, server_default="all"),
        sa.Column("recipients_count", sa.Integer(), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_email_broadcasts_status_updated_at",
        "email_broadcasts",
        ["status", "updated_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_email_broadcasts_status_updated_at", table_name="email_broadcasts")
    op.drop_table("email_broadcasts")
