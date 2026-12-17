"""One control experiment per database, independent of M02 and session expiry."""

from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.execute("ALTER TABLE usage_hold ADD COLUMN control_run_id uuid")


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM usage_hold WHERE control_run_id IS NOT NULL) THEN
                RAISE EXCEPTION 'control_already_used';
            END IF;
        END $$
    """)
    op.drop_column("usage_hold", "control_run_id")
