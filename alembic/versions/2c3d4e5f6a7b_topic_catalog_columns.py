"""topic catalog columns: listed, phrases, area and weekly volume, a unique
listed name, and a Text normalized_query for long OR'd catalog queries

Revision ID: 2c3d4e5f6a7b
Revises: 1b2c3d4e5f6a
Create Date: 2026-11-28 09:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "2c3d4e5f6a7b"
down_revision: Union[str, Sequence[str], None] = "1b2c3d4e5f6a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("topics", sa.Column("listed", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("topics", sa.Column("phrases", postgresql.ARRAY(sa.Text()), nullable=True))
    op.add_column("topics", sa.Column("area", sa.String(100), nullable=True))
    op.add_column("topics", sa.Column("per_week", sa.Float(), nullable=True))
    op.add_column("topics", sa.Column("per_week_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("topics", "normalized_query", type_=sa.Text(), existing_type=sa.String(200))
    op.create_index(
        "uq_topics_listed_name", "topics", [sa.text("lower(name)")], unique=True,
        postgresql_where=sa.text("listed"),
    )


def downgrade() -> None:
    op.drop_index("uq_topics_listed_name", table_name="topics")
    # Only catalog topics have queries this long, and they can't exist
    # before this revision.
    op.execute("DELETE FROM topics WHERE length(normalized_query) > 200")
    op.alter_column("topics", "normalized_query", type_=sa.String(200), existing_type=sa.Text())
    for column in ("per_week_checked_at", "per_week", "area", "phrases", "listed"):
        op.drop_column("topics", column)
