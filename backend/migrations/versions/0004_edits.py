"""Append one audit event per committed review edit."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""
        CREATE TABLE edits (
            id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES runs ON DELETE CASCADE,
            revision bigint NOT NULL CHECK (revision > 0),
            target_type text NOT NULL,
            target_id uuid NOT NULL,
            before_json jsonb NOT NULL,
            after_json jsonb NOT NULL,
            actor_session_id uuid NOT NULL REFERENCES sessions ON DELETE CASCADE,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (run_id, revision)
        )
    """)


def downgrade():
    op.drop_table("edits")
