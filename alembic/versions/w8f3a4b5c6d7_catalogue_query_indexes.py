"""Build catalogue query indexes without blocking writes.

Revision ID: w8f3a4b5c6d7
Revises: v7e2f3a4b5c6
"""
from alembic import op
import sqlalchemy as sa

revision = "w8f3a4b5c6d7"
down_revision = "v7e2f3a4b5c6"
branch_labels = None
depends_on = None


def _create(name, table, columns, **kwargs):
    # A failed concurrent build leaves an invalid index. Retrying a partially
    # applied migration must repair it rather than silently skip it forever.
    valid = op.get_bind().scalar(sa.text(
        "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
    ), {"name": name})
    if valid is False:
        op.drop_index(name, table_name=table, postgresql_concurrently=True)
    op.create_index(
        name, table, columns, if_not_exists=True,
        postgresql_concurrently=True, **kwargs,
    )


def upgrade():
    with op.get_context().autocommit_block():
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        _create(
            "ix_loops_ready_catalogue", "loops",
            ["position", sa.text("created_at DESC"), sa.text("id DESC")],
            postgresql_where=sa.text("status = 'ready'"),
        )
        for column in ("title", "description"):
            _create(
                f"ix_loops_{column}_trgm", "loops", [column],
                postgresql_using="gin", postgresql_ops={column: "gin_trgm_ops"},
            )
        _create("ix_loops_tags_gin", "loops", ["tags"], postgresql_using="gin")
        for table in ("loops", "drones", "drum_kits"):
            _create(
                f"ix_{table}_producer_created", table,
                ["created_by", sa.text("created_at DESC"), sa.text("id DESC")],
            )


def downgrade():
    with op.get_context().autocommit_block():
        for table in ("loops", "drones", "drum_kits"):
            op.drop_index(
                f"ix_{table}_producer_created", table_name=table,
                if_exists=True, postgresql_concurrently=True,
            )
        for name in (
            "ix_loops_ready_catalogue", "ix_loops_title_trgm",
            "ix_loops_description_trgm", "ix_loops_tags_gin",
        ):
            op.drop_index(
                name, table_name="loops", if_exists=True,
                postgresql_concurrently=True,
            )
    # pg_trgm may be shared with other applications; do not remove it.
