"""Keep the exceptional 7B admission separate from the original run and its session."""
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""
        ALTER TABLE usage_hold ADD COLUMN control_retry_run_id uuid
        CHECK (control_retry_run_id IS NULL OR
               (control_run_id IS NOT NULL AND control_retry_run_id <> control_run_id))
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM usage_hold WHERE control_retry_run_id IS NOT NULL) THEN
                RAISE EXCEPTION 'control_retry_already_used';
            END IF;
        END $$
    """)
    op.drop_column("usage_hold", "control_retry_run_id")
