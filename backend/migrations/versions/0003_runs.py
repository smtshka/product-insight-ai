"""Session-owned runs, reviews and evidence for demo classification."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
        CREATE TABLE runs (
            id uuid PRIMARY KEY,
            session_id uuid NOT NULL REFERENCES sessions ON DELETE CASCADE,
            request_id uuid NOT NULL,
            fingerprint varchar(64) NOT NULL,
            format text NOT NULL CHECK (format IN ('csv','xlsx')),
            sheet text,
            column_name text NOT NULL,
            delimiter text,
            journey text NOT NULL,
            period_from date NOT NULL,
            period_to date NOT NULL CHECK (period_to >= period_from),
            duplicate_policy text NOT NULL CHECK (duplicate_policy IN ('first_only','keep_all')),
            eligible_count integer NOT NULL CHECK (eligible_count BETWEEN 1 AND 500),
            mode text NOT NULL CHECK (mode IN ('demo','live')),
            taxonomy_version text NOT NULL REFERENCES taxonomies(version),
            rules_version text NOT NULL,
            schema_version text NOT NULL,
            status text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued','running','completed','partial','failed')),
            stop_reason text,
            revision bigint NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            started_at timestamptz,
            last_claim_at timestamptz,
            finished_at timestamptz,
            UNIQUE (session_id,request_id)
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_active_run ON runs(session_id) "
               "WHERE status IN ('queued','running')")
    op.execute("CREATE INDEX run_history ON runs(session_id,created_at DESC)")
    op.execute("""
        CREATE TABLE reviews (
            id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES runs ON DELETE CASCADE,
            source_row integer NOT NULL CHECK (source_row BETWEEN 2 AND 501),
            original_text text,
            duplicate_of uuid,
            exclusion_reason text,
            status text NOT NULL CHECK (status IN
                ('invalid','excluded_duplicate','pending','processing','succeeded','failed','budget_exceeded')),
            validated_output jsonb,
            current_reason text,
            manual_at timestamptz,
            attempts integer NOT NULL DEFAULT 0,
            error_type text,
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            claim_id uuid,
            lease_until timestamptz,
            started_at timestamptz,
            finished_at timestamptz,
            UNIQUE (run_id,id),
            UNIQUE (run_id,source_row),
            FOREIGN KEY (run_id,duplicate_of) REFERENCES reviews(run_id,id),
            CHECK (duplicate_of <> id),
            CHECK ((status = 'processing') = (claim_id IS NOT NULL)),
            CHECK ((status = 'processing') = (lease_until IS NOT NULL)),
            CHECK ((status = 'succeeded') = (validated_output IS NOT NULL)),
            CHECK (status = 'invalid' OR original_text IS NOT NULL)
        )
    """)
    op.execute("CREATE INDEX review_queue ON reviews(run_id,status,next_attempt_at,source_row)")
    op.execute("""
        CREATE TABLE issues (
            id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES runs ON DELETE CASCADE,
            category text NOT NULL,
            subcategory text NOT NULL,
            entity text NOT NULL,
            UNIQUE (run_id,id),
            UNIQUE (run_id,category,subcategory,entity)
        )
    """)
    op.execute("""
        CREATE TABLE review_issues (
            run_id uuid NOT NULL,
            review_id uuid NOT NULL,
            issue_id uuid NOT NULL,
            quote_start integer NOT NULL CHECK (quote_start >= 0),
            quote_end integer NOT NULL CHECK (quote_end - quote_start BETWEEN 1 AND 120),
            source text NOT NULL CHECK (source IN ('demo','live','manual')),
            PRIMARY KEY (run_id,review_id,issue_id),
            FOREIGN KEY (run_id,review_id) REFERENCES reviews(run_id,id) ON DELETE CASCADE,
            FOREIGN KEY (run_id,issue_id) REFERENCES issues(run_id,id) ON DELETE CASCADE
        )
    """)


def downgrade():
    for table in ("review_issues", "issues", "reviews", "runs"):
        op.drop_table(table)
