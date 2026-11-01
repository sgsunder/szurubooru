"""
Drop recommendation weight from tag categories

Revision ID: c7a1e5b90d24
Created at: 2026-12-25 00:00:01.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "c7a1e5b90d24"
down_revision = "b2f4c8d1a6e3"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_column("tag_category", "recommendation_weight")


def downgrade():
    op.add_column(
        "tag_category",
        sa.Column(
            "recommendation_weight",
            sa.Float(),
            nullable=False,
            server_default="1.0",
        ),
    )
