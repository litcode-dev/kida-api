"""add mcp_access_keys table for admin-managed MCP API keys

Revision ID: r3a8b9c0d1e2
Revises: q2f7a8b9c0d1
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "r3a8b9c0d1e2"
down_revision = "q2f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_access_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("key_prefix", sa.String(24), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("usage_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_mcp_access_keys_key_hash", "mcp_access_keys", ["key_hash"], unique=True)
    op.create_index(
        "ix_mcp_access_keys_is_active_created_at",
        "mcp_access_keys",
        ["is_active", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_mcp_access_keys_is_active_created_at", table_name="mcp_access_keys")
    op.drop_index("ix_mcp_access_keys_key_hash", table_name="mcp_access_keys")
    op.drop_table("mcp_access_keys")
