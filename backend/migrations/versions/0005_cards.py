"""Research cards and selected evidence."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""
        CREATE TABLE cards (
            id uuid PRIMARY KEY,
            run_id uuid NOT NULL,
            issue_id uuid NOT NULL,
            hypothesis varchar(500) NOT NULL,
            question varchar(500) NOT NULL,
            state text NOT NULL CHECK (state IN ('draft','verified')),
            verified_at timestamptz,
            verified_revision bigint,
            UNIQUE (run_id,issue_id),
            FOREIGN KEY (run_id,issue_id) REFERENCES issues(run_id,id) ON DELETE CASCADE,
            CHECK ((state='verified') = (verified_at IS NOT NULL)),
            CHECK ((state='verified') = (verified_revision IS NOT NULL)),
            CHECK (state='draft' OR (btrim(hypothesis)<>'' AND btrim(question)<>''))
        )
    """)
    op.execute("""
        CREATE TABLE card_quotes (
            run_id uuid NOT NULL,
            issue_id uuid NOT NULL,
            review_id uuid NOT NULL,
            PRIMARY KEY (run_id,issue_id,review_id),
            FOREIGN KEY (run_id,issue_id) REFERENCES cards(run_id,issue_id) ON DELETE CASCADE,
            FOREIGN KEY (run_id,review_id,issue_id)
                REFERENCES review_issues(run_id,review_id,issue_id) ON DELETE CASCADE
        )
    """)


def downgrade():
    op.drop_table("card_quotes")
    op.drop_table("cards")
