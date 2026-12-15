"""add edm and neo_soul to the genre enum

Revision ID: y0b5c6d7e8f9
Revises: x9a4b5c6d7e8
Create Date: 2026-12-14 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = "y0b5c6d7e8f9"
down_revision = "x9a4b5c6d7e8"
branch_labels = None
depends_on = None

GENRE_TABLES = ["loops", "stem_packs"]

NEW_GENRES = ["edm", "neo_soul"]

# Where rows land if this revision is rolled back, since the earlier type has
# no room for them. EDM moves to afrohouse (electronic dance) and Neo-soul
# moves to rnb, their closest surviving neighbours.
DOWNGRADE_FALLBACK = {"edm": "afrohouse", "neo_soul": "rnb"}

# Every label the type holds *before* this revision, in order — the downgrade
# has to rebuild the type to remove labels.
GENRES_BEFORE = [
    "afrobeat", "amapiano", "trap", "boom_bap", "lo_fi", "gospel",
    "afrobeat_worship", "contemporary_worship", "dancehall", "afrohouse",
    "highlife_gospel", "african_praise", "drill", "seben", "reggae",
    "highlife", "soukous", "rumba", "afro_pop", "hip_hop", "rnb",
    "kompa", "fuji", "jazz", "blues", "country", "salsa",
]


def upgrade() -> None:
    for label in NEW_GENRES:
        op.execute(sa.text(f"ALTER TYPE genre ADD VALUE IF NOT EXISTS '{label}'"))


def downgrade() -> None:
    for table in GENRE_TABLES:
        for label, fallback in DOWNGRADE_FALLBACK.items():
            op.execute(sa.text(
                f"UPDATE {table} SET genre = '{fallback}' WHERE genre = '{label}'"
            ))

    kept = ", ".join(f"'{g}'" for g in GENRES_BEFORE)
    op.execute(sa.text("ALTER TYPE genre RENAME TO genre_old"))
    op.execute(sa.text(f"CREATE TYPE genre AS ENUM ({kept})"))
    for table in GENRE_TABLES:
        op.execute(sa.text(
            f"ALTER TABLE {table} ALTER COLUMN genre TYPE genre "
            "USING genre::text::genre"
        ))
    op.execute(sa.text("DROP TYPE genre_old"))
