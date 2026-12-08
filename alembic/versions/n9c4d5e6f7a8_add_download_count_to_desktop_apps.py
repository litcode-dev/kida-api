"""add download_count to desktop_apps

How many times each app's installers have been served through a download
link. Existing apps start from the links already used at least once, the
best figure the old data can give (repeat downloads were not recorded).

Revision ID: n9c4d5e6f7a8
Revises: m8b3c4d5e6f7
Create Date: 2026-12-08 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "n9c4d5e6f7a8"
down_revision = "m8b3c4d5e6f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "desktop_apps",
        sa.Column("download_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(
        """
        UPDATE desktop_apps AS a
        SET download_count = r.n
        FROM (
            SELECT app_id, count(*) AS n
            FROM app_download_requests
            WHERE app_id IS NOT NULL AND last_redeemed_at IS NOT NULL
            GROUP BY app_id
        ) AS r
        WHERE r.app_id = a.id
        """
    )


def downgrade() -> None:
    op.drop_column("desktop_apps", "download_count")
