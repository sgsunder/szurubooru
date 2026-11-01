"""
Create post proposed tag table

Revision ID: b2f4c8d1a6e3
Created at: 2026-12-25 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "b2f4c8d1a6e3"
down_revision = "4f8a2c6d1e90"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "post_proposed_tag",
        sa.Column("post_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Unicode(128), nullable=False),
        sa.Column("ord", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["post_id"], ["post.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("post_id", "name"),
    )
    op.create_index(
        "uq_post_proposed_tag_post_id_name",
        "post_proposed_tag",
        ["post_id", sa.text("lower(name)")],
        unique=True,
    )


def downgrade():
    op.drop_table("post_proposed_tag")
