"""One-shot jobs for the dedicated local Compose database. Never used on Render."""
import os
import sys

import psycopg
from psycopg import sql

from backend.app.catalog import read_taxonomy
from backend.app.database import make_engine
from backend.prepare import prepare


MIGRATOR = "insight_migrator"
APP = "insight_app"
TABLES = {
    "alembic_version", "taxonomies", "sessions", "import_previews", "runs",
    "reviews", "issues", "review_issues", "edits", "cards", "card_quotes",
    "daily_usage", "calls", "usage_hold",
}


def require(condition):
    if not condition:
        raise ValueError("invalid_local_roles")


def ensure_role(conn, name, password):
    existing = conn.execute("""
        SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
            OR rolreplication OR rolbypassrls)
            AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
            AND NOT EXISTS (SELECT FROM pg_database WHERE datdba=r.oid)
        FROM pg_roles r WHERE rolname=%s
    """, (name,)).fetchone()
    if existing:
        require(existing[0])
        # Do not silently rotate or take over an existing login.
        with psycopg.connect(host="db", dbname=conn.info.dbname, user=name,
                             password=password, connect_timeout=5):
            return
    verifier = conn.pgconn.encrypt_password(password.encode(), name.encode(), b"scram-sha-256")
    conn.execute(sql.SQL("""
        CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
            NOBYPASSRLS PASSWORD {}
    """).format(sql.Identifier(name), sql.Literal(verifier.decode())))


def require_idle(conn):
    require(conn.execute("""
        SELECT NOT EXISTS (
            SELECT 1 FROM public.runs WHERE status IN ('queued','running') OR reserved_calls>0
        )
    """).fetchone()[0])


def bootstrap(adopt=False):
    admin = os.environ["POSTGRES_USER"]
    db = os.environ["POSTGRES_DB"]
    passwords = [os.environ[k] for k in ("POSTGRES_PASSWORD", "MIGRATION_PASSWORD", "APP_DB_PASSWORD")]
    require(all(p.strip() for p in passwords) and len(set(passwords)) == 3)
    require(admin not in (MIGRATOR, APP) and db not in ("postgres", "template0", "template1"))
    with psycopg.connect(host="db", dbname=db, user=admin, password=passwords[0], connect_timeout=5) as conn:
        conn.execute("SET LOCAL search_path = pg_catalog")
        conn.execute("SET LOCAL lock_timeout = '5s'")
        tables = dict(conn.execute("""
            SELECT tablename, tableowner FROM pg_tables WHERE schemaname='public'
        """))
        if adopt:
            # Explicit, offline conversion of the known pre-split schema only.
            require(set(tables) == TABLES and set(tables.values()) == {admin})
            require(conn.execute("SELECT version_num FROM public.alembic_version").fetchall() == [("0010",)])
            conn.execute("LOCK TABLE public.runs IN ACCESS EXCLUSIVE MODE")
            require_idle(conn)
        elif not (set(tables) <= TABLES and all(v == MIGRATOR for v in tables.values())):
            raise SystemExit("existing_volume_requires_explicit_review")
        ensure_role(conn, MIGRATOR, passwords[1])
        ensure_role(conn, APP, passwords[2])
        database = sql.Identifier(db)
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(database))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO insight_migrator, insight_app").format(database))
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO insight_migrator")
        conn.execute("GRANT USAGE ON SCHEMA public TO insight_app")
        if adopt:
            for table in sorted(TABLES):
                conn.execute(sql.SQL("ALTER TABLE public.{} OWNER TO insight_migrator").format(sql.Identifier(table)))


# FOR SHARE on taxonomies and FOR UPDATE on usage_hold require UPDATE on at
# least one column. The policy prohibits writing any taxonomy row. The only
# legal singleton value is true. No counters or operator data are writable.
GRANTS = """
    ALTER TABLE taxonomies ENABLE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS demo_taxonomy ON taxonomies;
    CREATE POLICY demo_taxonomy ON taxonomies TO insight_app USING (true) WITH CHECK (false);
    GRANT SELECT ON alembic_version, taxonomies TO insight_app;
    GRANT UPDATE (version) ON taxonomies TO insight_app;
    GRANT SELECT (singleton, unresolved, review_required, payment_required),
          UPDATE (singleton) ON usage_hold TO insight_app;
    GRANT SELECT, INSERT, UPDATE (uploads), DELETE ON sessions TO insight_app;
    GRANT SELECT, INSERT ON import_previews, issues, edits TO insight_app;
    GRANT SELECT, INSERT, DELETE ON card_quotes TO insight_app;
    GRANT SELECT, INSERT, DELETE, UPDATE (quote_start, quote_end, source)
          ON review_issues TO insight_app;
    GRANT SELECT, INSERT, UPDATE (hypothesis, question, state, verified_at, verified_revision)
          ON cards TO insight_app;
    GRANT SELECT, INSERT (id, session_id, request_id, fingerprint, format, sheet, column_name,
          delimiter, journey, period_from, period_to, duplicate_policy, eligible_count,
          mode, taxonomy_version, rules_version, schema_version, model_version, prompt_version,
          dataset_version, dataset_hash, call_limit),
          UPDATE (status, revision, stop_reason, started_at, finished_at, last_claim_at)
          ON runs TO insight_app;
    GRANT SELECT, INSERT (id, run_id, source_row, original_text, duplicate_of, exclusion_reason, status),
          UPDATE (status, error_type, wait_reason, finished_at, claim_id, attempts,
                  started_at, lease_until, validated_output, current_reason, manual_at, next_attempt_at)
          ON reviews TO insight_app;
"""


def migrate():
    require(os.environ["POSTGRES_USER"] == MIGRATOR)
    engine = make_engine()
    try:
        prepare(engine, read_taxonomy())
        with engine.begin() as conn:
            conn.exec_driver_sql(GRANTS)
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        require(os.environ.get("POSTGRES_HOST") == "db" and not os.getenv("RENDER"))
        require(len(sys.argv) == 2 and sys.argv[1] in ("bootstrap", "adopt", "migrate"))
        if sys.argv[1] == "migrate":
            migrate()
        else:
            bootstrap(adopt=sys.argv[1] == "adopt")
    except Exception as exc:
        # Never pass SQL, connection strings or credential values to Compose logs.
        raise SystemExit("local_roles_failed: " + type(exc).__name__) from None
    print("local_roles_ready")
