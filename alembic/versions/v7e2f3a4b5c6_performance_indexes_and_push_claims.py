"""Add short push dispatch claims.

Revision ID: v7e2f3a4b5c6
Revises: u6d1e2f3a4b5
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "v7e2f3a4b5c6"
down_revision = "u6d1e2f3a4b5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("push_broadcasts", sa.Column(
        "dispatch_token", postgresql.UUID(as_uuid=True), nullable=True,
    ))
    op.add_column("push_broadcasts", sa.Column(
        "dispatch_started_at", sa.DateTime(timezone=True), nullable=True,
    ))


def downgrade():
    op.drop_column("push_broadcasts", "dispatch_started_at")
    op.drop_column("push_broadcasts", "dispatch_token")
