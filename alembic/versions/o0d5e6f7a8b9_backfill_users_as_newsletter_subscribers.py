"""backfill verified users as newsletter subscribers

Registered accounts are subscribed to the newsletter by default when verified.
Backfill existing verified users into newsletter_subscribers without touching
anyone who already subscribed or explicitly unsubscribed.

Revision ID: o0d5e6f7a8b9
Revises: n9c4d5e6f7a8
Create Date: 2026-12-09 00:00:00.000000
"""
from alembic import op

revision = "o0d5e6f7a8b9"
down_revision = "n9c4d5e6f7a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO newsletter_subscribers (id, email, is_active, subscribed_at)
        SELECT DISTINCT ON (lower(trim(u.email)))
            gen_random_uuid(),
            lower(trim(u.email)),
            true,
            COALESCE(u.created_at, now())
        FROM users AS u
        WHERE u.is_verified IS TRUE
          AND NOT EXISTS (
              SELECT 1
              FROM newsletter_subscribers AS ns
              WHERE lower(ns.email) = lower(trim(u.email))
          )
        ORDER BY lower(trim(u.email)), u.created_at ASC
        ON CONFLICT (email) DO NOTHING
        """
    )


def downgrade() -> None:
    # Backfilled rows cannot be told apart from manual newsletter signups, so
    # downgrade leaves existing subscriber rows intact.
    pass
