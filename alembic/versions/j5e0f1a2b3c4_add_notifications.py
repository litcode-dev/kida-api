"""add notifications, the in-app notification list

The first user is told about their loop request moving to in progress,
fulfilled or declined; the table is general so later notices can use it too.
Rows go with their user (ON DELETE CASCADE), so account deletion needs no
extra step.

Revision ID: j5e0f1a2b3c4
Revises: i4d9e0f1a2b3
Create Date: 2026-12-07 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "j5e0f1a2b3c4"
down_revision = "i4d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("""
        CREATE TABLE IF NOT EXISTS notifications (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            type VARCHAR(64) NOT NULL,
            title VARCHAR(255) NOT NULL,
            body TEXT NOT NULL,
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            read_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
        )
    """))
    op.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_id_created_at "
        "ON notifications (user_id, created_at)"
    ))
    op.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_id_unread "
        "ON notifications (user_id) WHERE read_at IS NULL"
    ))


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS notifications"))
