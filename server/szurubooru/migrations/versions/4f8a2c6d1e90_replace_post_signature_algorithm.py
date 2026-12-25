"""
Replace post signature algorithm

Adds perceptual hashes and drops the word index. Existing signatures lack the
hashes, and some are stale, so all are deleted; the server regenerates them
from the post files on startup.

Revision ID: 4f8a2c6d1e90
Created at: 2026-12-25 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "4f8a2c6d1e90"
down_revision = "9b3e6f21a7d4"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("DELETE FROM post_signature")
    op.drop_column("post_signature", "words")
    op.add_column(
        "post_signature",
        sa.Column("hashes", sa.LargeBinary(), nullable=False),
    )


def downgrade():
    op.execute("DELETE FROM post_signature")
    op.drop_column("post_signature", "hashes")
    op.add_column(
        "post_signature",
        sa.Column(
            "words",
            sa.dialects.postgresql.ARRAY(sa.Integer, dimensions=1),
            nullable=False,
            index=True,
        ),
    )
