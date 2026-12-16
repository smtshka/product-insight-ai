"""Keep operator releases independent of session retention."""

from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.execute("""
        ALTER TABLE usage_hold ADD COLUMN review_required boolean NOT NULL DEFAULT false,
            ADD COLUMN releases jsonb NOT NULL DEFAULT '[]'
            CHECK (jsonb_typeof(releases)='array')
    """)
    op.execute("UPDATE usage_hold SET review_required=true WHERE unresolved>0")


def downgrade():
    op.drop_column("usage_hold", "review_required")
    op.drop_column("usage_hold", "releases")
