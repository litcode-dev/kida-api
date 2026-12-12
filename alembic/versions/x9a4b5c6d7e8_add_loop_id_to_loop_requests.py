"""Attach the fulfilling loop to a loop request.

Revision ID: x9a4b5c6d7e8
Revises: w8f3a4b5c6d7
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "x9a4b5c6d7e8"
down_revision = "w8f3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable: most requests have no loop, and a fulfilled one may not either.
    # SET NULL so deleting a loop leaves the request in place.
    op.add_column(
        "loop_requests",
        sa.Column("loop_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_loop_requests_loop_id_loops",
        "loop_requests", "loops",
        ["loop_id"], ["id"],
        ondelete="SET NULL",
    )
    # Deleting a loop looks up the requests pointing at it.
    op.create_index("ix_loop_requests_loop_id", "loop_requests", ["loop_id"])


def downgrade() -> None:
    op.drop_index("ix_loop_requests_loop_id", table_name="loop_requests")
    op.drop_constraint("fk_loop_requests_loop_id_loops", "loop_requests", type_="foreignkey")
    op.drop_column("loop_requests", "loop_id")
