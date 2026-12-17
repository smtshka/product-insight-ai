"""Keep the one-shot operator grant beyond run and session retention."""

from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    # Deliberately no FK: the run can expire, the consumed grant cannot.
    op.execute("ALTER TABLE usage_hold ADD COLUMN m02_run_id uuid")


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM usage_hold WHERE m02_run_id IS NOT NULL) THEN
                RAISE EXCEPTION 'm02_already_used';
            END IF;
        END $$
    """)
    op.drop_column("usage_hold", "m02_run_id")
