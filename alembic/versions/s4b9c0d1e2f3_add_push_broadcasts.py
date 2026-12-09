"""add push_broadcasts table for push notification drafts and sent history

Revision ID: s4b9c0d1e2f3
Revises: r3a8b9c0d1e2
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "s4b9c0d1e2f3"
down_revision = "r3a8b9c0d1e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_broadcasts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("target_type", sa.String(24), nullable=False, server_default="broadcast"),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("image_url", sa.String(1000), nullable=True),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("segment", sa.String(120), nullable=True),
        sa.Column(
            "user_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("recipients_count", sa.Integer(), nullable=True),
        sa.Column("onesignal_response", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
        "ix_push_broadcasts_status_updated_at",
        "push_broadcasts",
        ["status", "updated_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_push_broadcasts_status_updated_at", table_name="push_broadcasts")
    op.drop_table("push_broadcasts")
