"""add app_download_requests.emailed_at, set once the link email is really sent

The resend cooldown used to count every fulfilled request, so a request whose
email failed still blocked a retry for 15 minutes. It now counts only rows
with emailed_at set. Existing rows stay null: at worst one address gets one
extra email during the first 15 minutes after deploy.

Revision ID: l7a2b3c4d5e6
Revises: k6f1a2b3c4d5
Create Date: 2026-12-07 23:45:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "l7a2b3c4d5e6"
down_revision = "k6f1a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text(
        "ALTER TABLE app_download_requests "
        "ADD COLUMN IF NOT EXISTS emailed_at TIMESTAMP WITH TIME ZONE"
    ))


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE app_download_requests DROP COLUMN IF EXISTS emailed_at"))
