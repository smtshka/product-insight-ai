"""Persistent generation reservations and provider holds."""

from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""
        ALTER TABLE runs
          ADD COLUMN dataset_version text,
          ADD COLUMN dataset_hash text,
          ADD COLUMN model_version text,
          ADD COLUMN prompt_version text,
          ADD COLUMN call_limit integer CHECK (call_limit BETWEEN 0 AND 120),
          ADD COLUMN used_calls integer NOT NULL DEFAULT 0 CHECK (used_calls >= 0),
          ADD COLUMN reserved_calls integer NOT NULL DEFAULT 0 CHECK (reserved_calls BETWEEN 0 AND 1),
          ADD COLUMN confirmed_tokens bigint NOT NULL DEFAULT 0 CHECK (confirmed_tokens >= 0),
          ADD COLUMN unknown_calls integer NOT NULL DEFAULT 0 CHECK (unknown_calls BETWEEN 0 AND used_calls),
          ADD CHECK (mode='demo' OR (dataset_version IS NOT NULL AND dataset_hash IS NOT NULL
              AND model_version IS NOT NULL AND prompt_version IS NOT NULL AND call_limit IS NOT NULL)),
          ADD CHECK (used_calls + reserved_calls <= call_limit)
    """)
    op.execute("""
        ALTER TABLE reviews
          ADD COLUMN repair_used boolean NOT NULL DEFAULT false,
          ADD COLUMN repair_code text,
          ADD COLUMN batch_cap integer NOT NULL DEFAULT 5 CHECK (batch_cap BETWEEN 1 AND 5),
          ADD COLUMN budget_waits integer NOT NULL DEFAULT 0 CHECK (budget_waits BETWEEN 0 AND 6),
          ADD COLUMN wait_reason text CHECK (wait_reason IN ('provider_retry','budget_reserved'))
    """)
    op.execute("""
        CREATE TABLE daily_usage (
            day_utc date PRIMARY KEY,
            used_calls integer NOT NULL DEFAULT 0 CHECK (used_calls >= 0),
            reserved_calls integer NOT NULL DEFAULT 0 CHECK (reserved_calls BETWEEN 0 AND 2),
            confirmed_tokens bigint NOT NULL DEFAULT 0 CHECK (confirmed_tokens >= 0),
            unknown_calls integer NOT NULL DEFAULT 0 CHECK (unknown_calls BETWEEN 0 AND used_calls),
            CHECK (used_calls + reserved_calls <= 480)
        )
    """)
    op.execute("""
        CREATE TABLE usage_hold (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            unresolved integer NOT NULL DEFAULT 0 CHECK (unresolved >= 0),
            payment_required boolean NOT NULL DEFAULT false,
            retry_at timestamptz,
            reconciliation jsonb NOT NULL DEFAULT '{}'
        )
    """)
    op.execute("INSERT INTO usage_hold DEFAULT VALUES")
    op.execute("""
        CREATE TABLE calls (
            claim_id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES runs ON DELETE CASCADE,
            budget_day date NOT NULL REFERENCES daily_usage,
            review_ids uuid[] NOT NULL,
            kind text NOT NULL CHECK (kind IN ('classify','retry','repair')),
            is_repair boolean NOT NULL,
            model_version text NOT NULL,
            prompt_version text NOT NULL,
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            finished_at timestamptz,
            duration_ms bigint,
            state text NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved','closed')),
            sent_or_possible boolean NOT NULL DEFAULT false,
            usage_unknown boolean NOT NULL DEFAULT false,
            input_tokens bigint CHECK (input_tokens >= 0),
            output_tokens bigint CHECK (output_tokens >= 0),
            error_type text,
            violations jsonb NOT NULL DEFAULT '[]',
            CHECK ((state='closed') = (finished_at IS NOT NULL)),
            CHECK ((input_tokens IS NULL) = (output_tokens IS NULL)),
            CHECK (state='reserved' OR usage_unknown = (input_tokens IS NULL))
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_reservation ON calls(run_id) WHERE state='reserved'")


def downgrade():
    for table in ("calls", "usage_hold", "daily_usage"):
        op.drop_table(table)
    for name in ("wait_reason", "budget_waits", "batch_cap", "repair_code", "repair_used"):
        op.drop_column("reviews", name)
    for name in ("unknown_calls", "confirmed_tokens", "reserved_calls", "used_calls",
                 "call_limit", "prompt_version", "model_version", "dataset_hash", "dataset_version"):
        op.drop_column("runs", name)
