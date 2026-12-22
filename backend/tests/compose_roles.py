"""Explicit CI suite inside the Compose app. No test-schema owner credentials."""
import os

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from backend.app.catalog import read_taxonomy
from backend.app.database import is_ready, make_engine
from backend.local_roles import APP, MIGRATOR, TABLES, require_idle


@pytest.fixture(scope="module")
def runtime():
    assert os.getenv("CHECK_COMPOSE_ROLES") == "1"
    assert os.getenv("POSTGRES_HOST") == "db" and os.getenv("APP_MODE") == "demo"
    assert os.getenv("POSTGRES_USER") == APP
    assert not {"MIGRATION_PASSWORD", "APP_DB_PASSWORD", "DATABASE_URL"}.intersection(os.environ)
    engine = make_engine()
    try:
        assert is_ready(engine, read_taxonomy())
        yield engine
    finally:
        engine.dispose()


def test_logins_and_database(runtime):
    with runtime.connect() as conn:
        assert conn.scalar(text("SELECT current_user = session_user AND current_user=:app"), {"app": APP})
        roles = conn.execute(text("""
            SELECT rolname, rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole
                OR rolbypassrls OR rolreplication OR pg_has_role(r.oid, d.datdba, 'SET')
                OR has_database_privilege(r.oid,d.oid,'CREATE')
                OR has_database_privilege(r.oid,d.oid,'TEMP')
                OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)),
                has_schema_privilege(r.oid,'public','CREATE')
            FROM pg_roles r CROSS JOIN pg_database d
            WHERE d.datname=current_database() AND rolname IN (:app,:migrator)
            ORDER BY rolname
        """), {"app": APP, "migrator": MIGRATOR}).all()
        assert roles == [(APP, True, False), (MIGRATOR, True, True)]
        assert not conn.scalar(text("SELECT pg_has_role(:role,'SET')"), {"role": MIGRATOR})


def test_ownership_and_rights(runtime):
    with runtime.connect() as conn:
        owners = conn.execute(text("""
            SELECT tablename,tableowner FROM pg_tables WHERE schemaname='public'
        """)).all()
        assert dict(owners) == dict.fromkeys(TABLES, MIGRATOR)
        assert not conn.scalar(text("""
            SELECT bool_or(has_table_privilege(oid,'TRUNCATE, REFERENCES, TRIGGER, MAINTAIN'))
            FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
        """))
        assert set(conn.scalars(text("""
            SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace
              AND relkind='r' AND has_table_privilege(oid,'DELETE')
        """))) == {"sessions", "review_issues", "card_quotes"}
        assert not conn.scalar(text("""
            SELECT bool_or(has_any_column_privilege(oid,'SELECT, INSERT, UPDATE'))
            FROM pg_class WHERE relnamespace='public'::regnamespace
              AND relname IN ('calls','daily_usage')
        """))
        assert set(conn.scalars(text("""
            SELECT attname FROM pg_attribute WHERE attrelid='usage_hold'::regclass
              AND attnum>0 AND has_column_privilege(attrelid,attnum,'UPDATE')
        """))) == {"singleton"}


@pytest.mark.parametrize("operation", [
    "CREATE TABLE public.permission_test (id int)",
    "UPDATE alembic_version SET version_num=version_num WHERE false",
    "UPDATE reviews SET original_text=original_text WHERE false",
    "UPDATE runs SET eligible_count=eligible_count WHERE false",
    "UPDATE runs SET used_calls=0 WHERE false",
    "UPDATE usage_hold SET unresolved=0 WHERE false",
    "UPDATE taxonomies SET checksum=checksum WHERE false",
    "UPDATE taxonomies SET version=version",
    "DELETE FROM edits WHERE false",
    "SELECT * FROM calls LIMIT 0",
])
def test_forbidden_operations(runtime, operation):
    # Constant statements only. The connection always rolls back, even on unexpected success.
    with runtime.connect() as conn:
        with pytest.raises(ProgrammingError) as error:
            conn.exec_driver_sql(operation)
        assert error.value.orig.sqlstate == "42501"


def test_demo_locks_and_session_cleanup(runtime):
    with runtime.connect() as conn:
        assert conn.scalar(text("SELECT singleton FROM usage_hold FOR UPDATE"))
        assert conn.scalar(text("SELECT version FROM taxonomies FOR SHARE"))
        conn.execute(text("DELETE FROM sessions WHERE false"))


def test_offline_adoption_requires_idle_runs(runtime):
    # Uncommitted synthetic rows cannot be claimed by the running worker.
    with runtime.connect() as conn:
        conn.begin()
        db = conn.connection.driver_connection
        require_idle(db)
        run_id = db.execute("""
            WITH owner AS (
                INSERT INTO sessions(id, token_hash, created_at, expires_at)
                VALUES (gen_random_uuid(), repeat('a',64), now(), now()+interval '1 hour')
                RETURNING id
            )
            INSERT INTO runs(id,session_id,request_id,fingerprint,format,column_name,journey,
                             period_from,period_to,duplicate_policy,eligible_count,mode,
                             taxonomy_version,rules_version,schema_version)
            SELECT gen_random_uuid(),owner.id,gen_random_uuid(),repeat('b',64),'csv','text',
                   'phone_transfer',current_date,current_date,'first_only',1,'demo',version,'demo','test'
            FROM owner CROSS JOIN taxonomies LIMIT 1 RETURNING id
        """).fetchone()[0]
        with pytest.raises(ValueError, match="invalid_local_roles"):
            require_idle(db)
        db.execute("UPDATE runs SET status='running' WHERE id=%s", (run_id,))
        with pytest.raises(ValueError, match="invalid_local_roles"):
            require_idle(db)
        db.execute("UPDATE runs SET status='completed' WHERE id=%s", (run_id,))
        require_idle(db)
