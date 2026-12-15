"""Store immutable taxonomy snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None


def upgrade():
    op.create_table(
        "taxonomies",
        sa.Column("version", sa.Text(), primary_key=True),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("content_json", JSONB(), nullable=False),
    )


def downgrade():
    op.drop_table("taxonomies")
