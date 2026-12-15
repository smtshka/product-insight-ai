"""PostgreSQL-backed workers for local demo rules only."""

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import demo
from .catalog import VERSION, read_taxonomy
from .classification import BatchResult, validate_batch

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    claim_id: UUID
    rows: tuple


def advance(conn, run_id, error=None):
    counts = conn.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('pending','processing')) AS active,
               count(*) FILTER (WHERE status='succeeded') AS ok
        FROM reviews WHERE run_id=:run
    """), {"run": run_id}).one()
    conn.execute(text("""
        UPDATE runs SET revision=revision+1, stop_reason=coalesce(:error,stop_reason),
          status=CASE WHEN :active>0 THEN 'running' WHEN :ok=eligible_count THEN 'completed'
                      WHEN :ok=0 THEN 'failed' ELSE 'partial' END,
          finished_at=CASE WHEN :active=0 THEN clock_timestamp() END
        WHERE id=:run
    """), dict(run=run_id, active=counts.active, ok=counts.ok, error=error))


def fail_remaining(conn, run_id, error):
    conn.execute(text("""
        UPDATE reviews SET status='failed', error_type=:error, finished_at=clock_timestamp(),
            lease_until=NULL,claim_id=NULL
        WHERE run_id=:run AND status IN ('pending','processing')
    """), dict(run=run_id, error=error))
    advance(conn, run_id, error)


def claim(engine):
    with engine.begin() as conn:
        # Keep the capacity check and assignment atomic even with concurrent pollers.
        if not conn.scalar(text("SELECT pg_try_advisory_xact_lock(31002)")):
            return None
        if conn.scalar(text("SELECT count(DISTINCT claim_id) FROM reviews WHERE status='processing'")) >= 2:
            return None
        run = conn.execute(text("""
            SELECT a.* FROM runs a JOIN sessions s ON s.id=a.session_id
            WHERE a.mode='demo' AND a.status IN ('queued','running') AND s.expires_at>clock_timestamp()
              AND NOT EXISTS (SELECT FROM reviews WHERE run_id=a.id AND status='processing')
              AND EXISTS (SELECT FROM reviews WHERE run_id=a.id AND status='pending'
                          AND next_attempt_at<=clock_timestamp())
            ORDER BY a.last_claim_at NULLS FIRST,a.created_at,a.id
            LIMIT 1 FOR UPDATE OF a SKIP LOCKED
        """)).one_or_none()
        if not run:
            return None
        if (run.rules_version, run.schema_version, run.taxonomy_version) != (
                demo.VERSION, demo.SCHEMA, VERSION):
            fail_remaining(conn, run.id, "configuration_unavailable")
            return None
        candidates = conn.execute(text("""
            SELECT id,source_row,original_text FROM reviews
            WHERE run_id=:run AND status='pending' AND next_attempt_at<=clock_timestamp()
            ORDER BY next_attempt_at,source_row LIMIT 5 FOR UPDATE SKIP LOCKED
        """), {"run": run.id})
        size = 0
        rows = []
        for row in candidates:
            size += len(row.original_text)
            if size > 4000:
                break
            rows.append(row)
        if not rows:
            return None
        batch = Claim(run.id, uuid4(), tuple(rows))
        conn.execute(text("""
            UPDATE reviews SET status='processing',claim_id=:claim,attempts=attempts+1,
                started_at=coalesce(started_at,now()),lease_until=statement_timestamp()+interval '120 seconds'
            WHERE id=ANY(:ids)
        """), {"claim": batch.claim_id, "ids": [r.id for r in rows]})
        conn.execute(text("""
            UPDATE runs SET status='running',revision=revision+1,started_at=coalesce(started_at,now()),
                            last_claim_at=clock_timestamp() WHERE id=:run
        """), {"run": run.id})
        return batch


def evaluate(batch):
    # No database connection is held while the classifier is working.
    inputs = {r.source_row: r.original_text for r in batch.rows}
    output = BatchResult(items=[demo.classify(n, value) for n, value in inputs.items()])
    return validate_batch(output.model_dump_json(), inputs, read_taxonomy())


def finish(engine, batch, output):
    params = {"run": batch.run_id, "claim": batch.claim_id}
    with engine.begin() as conn:
        run = conn.execute(text("""
            SELECT session_id FROM runs WHERE id=:run AND mode='demo' AND status='running'
            FOR UPDATE
        """), params).one_or_none()
        if not run:
            return False
        current = conn.execute(text("""
            SELECT id,claim_id,lease_until>clock_timestamp() AS valid FROM reviews
            WHERE run_id=:run AND status='processing' FOR UPDATE
        """), params).all()
        if ({r.id for r in current} != {r.id for r in batch.rows}
                or any(not r.valid or r.claim_id != batch.claim_id for r in current)):
            return False
        if not conn.scalar(text("SELECT expires_at>clock_timestamp() FROM sessions WHERE id=:id"),
                           {"id": run.session_id}):
            fail_remaining(conn, batch.run_id, "session_expired")
            return False

        if output is None:
            conn.execute(text("""
                UPDATE reviews SET status='failed',error_type='invalid_output',
                    finished_at=clock_timestamp(),lease_until=NULL,claim_id=NULL
                WHERE run_id=:run AND claim_id=:claim
            """), params)
            advance(conn, batch.run_id, "invalid_output")
            return True

        issues = {(i.category, i.subcategory, i.entity): i.id for i in
                  conn.execute(text("SELECT * FROM issues WHERE run_id=:run"), params)}
        rows = {r.source_row: r for r in batch.rows}
        if sorted(r.row_id for r in output.items) != sorted(rows):
            raise ValueError("invalid_ids")
        links = []
        for result in output.items:
            row = rows[result.row_id]
            conn.execute(text("""
                UPDATE reviews SET status='succeeded',validated_output=:output,current_reason=:reason,
                    finished_at=clock_timestamp(),claim_id=NULL,lease_until=NULL,error_type=NULL
                WHERE id=:id AND run_id=:run AND claim_id=:claim
            """), dict(params, id=row.id, output=Jsonb(result.model_dump()), reason=result.reason))
            for p in result.problems:
                start = row.original_text.index(p.quote)
                links.append(dict(run=batch.run_id, review=row.id,
                                  issue=issues[p.category, p.subcategory, p.entity],
                                  start=start, end=start + len(p.quote)))
        if links:
            conn.execute(text("""
                INSERT INTO review_issues(run_id,review_id,issue_id,quote_start,quote_end,source)
                VALUES (:run,:review,:issue,:start,:end,'demo')
            """), links)
        advance(conn, batch.run_id)
        return True


def recover(engine):
    with engine.begin() as conn:
        runs = conn.execute(text("""
            SELECT a.id,s.expires_at<=clock_timestamp() AS expired
            FROM runs a JOIN sessions s ON a.session_id=s.id
            WHERE a.mode='demo' AND a.status IN ('queued','running')
              AND (s.expires_at<=clock_timestamp() OR EXISTS (
                SELECT FROM reviews WHERE run_id=a.id AND status='processing'
                                        AND lease_until<=clock_timestamp()))
            ORDER BY a.id FOR UPDATE OF a SKIP LOCKED
        """)).all()
        for run in runs:
            if run.expired:
                fail_remaining(conn, run.id, "session_expired")
                continue
            recovered = conn.execute(text("""
                UPDATE reviews SET claim_id=NULL,lease_until=NULL,
                    status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'pending' END,
                    next_attempt_at=clock_timestamp()+interval '2 seconds',
                    error_type=CASE WHEN attempts>=3 THEN 'lease_expired' END,
                    finished_at=CASE WHEN attempts>=3 THEN clock_timestamp() END
                WHERE run_id=:run AND status='processing' AND lease_until<=clock_timestamp()
                RETURNING status
            """), {"run": run.id}).all()
            if recovered:
                advance(conn, run.id, "lease_expired" if any(r.status == "failed" for r in recovered) else None)


def process_one(engine):
    batch = claim(engine)
    if not batch:
        return False
    try:
        result = evaluate(batch)
    except (ValueError, OSError):
        result = None
    return finish(engine, batch, result)


async def loop(engine, *, maintenance=False):
    while True:
        try:
            worked = await asyncio.to_thread(recover if maintenance else process_one, engine)
        except SQLAlchemyError:
            log.warning("queue_database_unavailable")
            worked = False
        except Exception:
            # Leave any outstanding claim for lease recovery. Never log review content.
            log.error("queue_internal_error")
            worked = False
        await asyncio.sleep(30 if maintenance else (0 if worked else 0.4))
