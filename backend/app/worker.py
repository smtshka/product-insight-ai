"""PostgreSQL-backed workers for demo and isolated provider processing."""

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from . import budget, demo
from .queue_state import advance, fail_remaining, store_results
from .catalog import VERSION, read_taxonomy
from .classification import BatchResult, validate_batch
from .database import transaction
from .imports import MAX_CHARS

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    claim_id: UUID
    rows: tuple


def claim(engine, provider=None, *, only_run=None):
    mode = "live" if provider else "demo"
    # Reclaim before taking the queue mutex. Nested operator transactions
    # already own the usage locks and must not start a second transaction.
    if isinstance(engine, Engine):
        with engine.connect() as conn:
            stale = conn.scalar(text("""
                SELECT EXISTS (SELECT FROM reviews WHERE status='processing'
                               AND lease_until<=clock_timestamp())
            """))
        if stale:
            recover(engine, provider, expired_only=True)
    with transaction(engine) as conn:
        # Keep the capacity check and assignment atomic even with concurrent pollers.
        # Scope the mutex to the physical queue. Test schemas share one database.
        if not conn.scalar(text("SELECT pg_try_advisory_xact_lock(31002, 'runs'::regclass::oid::int)")):
            return None
        if conn.scalar(text("""
            SELECT count(DISTINCT claim_id) FROM reviews
            WHERE status='processing' AND lease_until>clock_timestamp()
        """)) >= 2:
            return None
        blocked = None
        if provider:
            hold = conn.execute(text("""
                SELECT retry_at>clock_timestamp() AS cooling, unresolved, review_required, payment_required
                FROM usage_hold FOR UPDATE
            """)).one()
            if hold.payment_required:
                blocked = "payment_required"
            elif hold.unresolved or hold.review_required:
                blocked = "usage_unknown"
            elif hold.cooling:
                return None
        run = conn.execute(text("""
            SELECT a.* FROM runs a JOIN sessions s ON s.id=a.session_id
            WHERE a.mode=:mode AND a.status IN ('queued','running') AND s.expires_at>clock_timestamp()
              AND (CAST(:only_run AS uuid) IS NULL OR a.id=:only_run)
              AND NOT EXISTS (SELECT FROM reviews WHERE run_id=a.id AND status='processing')
              AND EXISTS (SELECT FROM reviews WHERE run_id=a.id AND status='pending'
                          AND next_attempt_at<=clock_timestamp())
            ORDER BY a.last_claim_at NULLS FIRST,a.created_at,a.id
            LIMIT 1 FOR UPDATE OF a SKIP LOCKED
        """), {"mode": mode, "only_run": only_run}).one_or_none()
        if not run:
            return None
        if blocked:
            fail_remaining(conn, run.id, blocked)
            return None
        if provider:
            if not provider.matches(run):
                fail_remaining(conn, run.id, "configuration_unavailable")
                return None
        elif (run.rules_version, run.schema_version, run.taxonomy_version) != (
                demo.VERSION, demo.SCHEMA, VERSION):
            fail_remaining(conn, run.id, "configuration_unavailable")
            return None
        candidates = conn.execute(text("""
            SELECT id,source_row,original_text,batch_cap,repair_code,budget_waits FROM reviews
            WHERE run_id=:run AND status='pending' AND next_attempt_at<=clock_timestamp()
            ORDER BY next_attempt_at,source_row LIMIT 5 FOR UPDATE SKIP LOCKED
        """), {"run": run.id})
        size = 0
        rows = []
        cap = 5
        oversized = []
        for row in candidates:
            if len(row.original_text) > MAX_CHARS:
                oversized.append(row.id)
                continue
            cap = min(cap, 1 if row.repair_code else row.batch_cap)
            if len(rows) >= cap or (rows and row.budget_waits != rows[0].budget_waits):
                break
            size += len(row.original_text)
            if size > 4000:
                break
            rows.append(row)
        if oversized:
            conn.execute(text("""
                UPDATE reviews SET status='failed',error_type='input_too_large',
                    wait_reason=NULL,finished_at=clock_timestamp() WHERE id=ANY(:ids)
            """), {"ids": oversized})
            if not rows:
                advance(conn, run.id, "input_too_large")
        if not rows:
            return None
        batch = Claim(run.id, uuid4(), tuple(rows))
        conn.execute(text("""
            UPDATE reviews SET status='processing',claim_id=:claim,attempts=attempts+:increment,
                wait_reason=NULL,
                started_at=coalesce(started_at,now()),lease_until=statement_timestamp()+interval '120 seconds'
            WHERE id=ANY(:ids)
        """), {"claim": batch.claim_id, "increment": 0 if provider else 1, "ids": [r.id for r in rows]})
        conn.execute(text("""
            UPDATE runs SET status='running',revision=revision+1,started_at=coalesce(started_at,now()),
                            stop_reason=CASE WHEN :oversized THEN 'input_too_large' ELSE stop_reason END,
                            last_claim_at=clock_timestamp() WHERE id=:run
        """), {"run": run.id, "oversized": bool(oversized)})
        return batch


def evaluate(batch):
    # No database connection is held while the classifier is working.
    inputs = {r.source_row: r.original_text for r in batch.rows}
    output = BatchResult(items=[demo.classify(n, value) for n, value in inputs.items()])
    return validate_batch(output.model_dump_json(), inputs, read_taxonomy())


def finish(engine, batch, output, *, error="invalid_output"):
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

        if output is not None and sorted(r.row_id for r in output.items) != sorted(r.source_row for r in batch.rows):
            output, error = None, "invalid_ids"
        if output is None:
            conn.execute(text("""
                UPDATE reviews SET status='failed',error_type=:error,
                    finished_at=clock_timestamp(),lease_until=NULL,claim_id=NULL
                WHERE run_id=:run AND claim_id=:claim
            """), dict(params, error=error))
            advance(conn, batch.run_id, error)
            return True

        store_results(conn, batch, output.items, "demo")
        advance(conn, batch.run_id)
        return True


def recover(engine, provider=None, *, expired_only=False):
    budget.recover(engine, provider, expired_only=expired_only)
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


def process_one(engine, provider=None):
    batch = claim(engine, provider)
    if not batch:
        return False
    if provider:
        payload = provider.payload(batch)
        if not budget.reserve(engine, batch, provider) or not budget.dispatch(engine, batch, provider):
            return False
        return budget.finish(engine, batch, provider.generate(batch, payload))
    try:
        result = evaluate(batch)
    except (ValueError, OSError) as exc:
        return finish(engine, batch, None, error="invalid_ids" if str(exc) == "invalid_ids" else "invalid_output")
    return finish(engine, batch, result)


async def loop(engine, *, maintenance=False, provider=None):
    while True:
        try:
            if maintenance:
                await asyncio.sleep(30)
                await asyncio.to_thread(recover, engine, provider)
                worked = False
            else:
                worked = await asyncio.to_thread(process_one, engine, provider)
        except SQLAlchemyError:
            log.warning("queue_database_unavailable")
            worked = False
        except Exception:
            # Leave any outstanding claim for lease recovery. Never log review content.
            log.error("queue_internal_error")
            worked = False
        if not maintenance:
            await asyncio.sleep(0 if worked else 0.4)
