"""topic_requests: readers' requests for topics that aren't in the catalog

Revision ID: 3d4e5f6a7b8c
Revises: 2c3d4e5f6a7b
Create Date: 2026-11-28 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "3d4e5f6a7b8c"
down_revision: Union[str, Sequence[str], None] = "2c3d4e5f6a7b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "topic_requests",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "subscriber_id", postgresql.UUID(as_uuid=False),
            sa.ForeignKey("subscribers.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("text", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("topic_id", postgresql.UUID(as_uuid=False), sa.ForeignKey("topics.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_topic_requests_subscriber_id", "topic_requests", ["subscriber_id"])


def downgrade() -> None:
    op.drop_index("ix_topic_requests_subscriber_id", table_name="topic_requests")
    op.drop_table("topic_requests")
