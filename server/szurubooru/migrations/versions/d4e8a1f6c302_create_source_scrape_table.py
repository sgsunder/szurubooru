"""
Create source scrape table

Revision ID: d4e8a1f6c302
Created at: 2026-12-26 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "d4e8a1f6c302"
down_revision = "c7a1e5b90d24"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "source_scrape",
        sa.Column("key", sa.Unicode(512), nullable=False),
        sa.Column("provider", sa.Unicode(32), nullable=False),
        sa.Column("url", sa.Unicode(2048), nullable=False),
        sa.Column("status", sa.Unicode(32), nullable=False),
        sa.Column("title", sa.UnicodeText(), nullable=True),
        sa.Column("description", sa.UnicodeText(), nullable=True),
        sa.Column("published_time", sa.DateTime(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_time", sa.DateTime(), nullable=False),
        sa.Column("scraped_time", sa.DateTime(), nullable=True),
        sa.Column("error", sa.UnicodeText(), nullable=True),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_index(
        "ix_source_scrape_queue",
        "source_scrape",
        ["status", "provider", "next_attempt_time"],
    )


def downgrade():
    op.drop_table("source_scrape")
