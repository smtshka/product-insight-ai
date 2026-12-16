"""Short PostgreSQL transactions. Never keep a DB connection during a generation."""

import random
from dataclasses import dataclass
from datetime import timedelta

from psycopg.types.json import Jsonb
from sqlalchemy import text

from .mozg import MODEL, REPAIR_CODES, Outcome
from .queue_state import advance, fail_remaining, store_results

RUN_THRESHOLD = 500_000
DAY_THRESHOLD = 2_000_000
WAIT = (5, 10, 20, 40, 60, 60)


@dataclass
class Locked:
    hold: object
    daily: object
    run: object
    call: object
    rows: list
    now: object
    expired: bool

    @property
    def valid(self):
        return all(r.lease_until > self.now for r in self.rows)

    def stop(self, provider):
        if self.expired:
            return "session_expired"
        if self.hold.payment_required:
            return "payment_required"
        if self.hold.unresolved:
            return "usage_unknown"
        if not provider.matches(self.run):
            return "configuration_unavailable"
        if (self.run.used_calls >= min(self.run.call_limit, provider.limits.per_run)
                or self.run.confirmed_tokens >= RUN_THRESHOLD):
            return "run_budget"
        if self.daily.used_calls >= provider.limits.per_day or self.daily.confirmed_tokens >= DAY_THRESHOLD:
            return "daily_budget"
        return None


def reservation_day(conn):
    return conn.scalar(text("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date"))


def lock(conn, batch, *, opening=False):
    # All writers serialize first on the persistent hold. A call's day never changes.
    hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
    args = dict(run=batch.run_id, claim=batch.claim_id)
    day = conn.scalar(text("SELECT budget_day FROM calls WHERE claim_id=:claim"), args)
    if opening:
        if day is not None:
            return None
        day = reservation_day(conn)
        conn.execute(text("INSERT INTO daily_usage(day_utc) VALUES (:day) ON CONFLICT DO NOTHING"), {"day": day})
    elif day is None:
        return None
    daily = conn.execute(text("SELECT * FROM daily_usage WHERE day_utc=:day FOR UPDATE"), {"day": day}).one()
    run = conn.execute(text("""
        SELECT * FROM runs WHERE id=:run AND mode='live' AND status='running' FOR UPDATE
    """), args).one_or_none()
    if not run:
        return None
    call = conn.execute(text("""
        SELECT * FROM calls WHERE claim_id=:claim AND run_id=:run AND state='reserved' FOR UPDATE
    """), args).one_or_none()
    if not opening and not call:
        return None
    rows = conn.execute(text("""
        SELECT * FROM reviews WHERE run_id=:run AND status='processing' ORDER BY id FOR UPDATE
    """), args).all()
    if (not rows or len(rows) != len(batch.rows) or any(r.claim_id != batch.claim_id for r in rows)
            or {r.id for r in rows} != {r.id for r in batch.rows}):
        return None
    now, expired = conn.execute(text("""
        SELECT clock_timestamp(),expires_at<=clock_timestamp() FROM sessions WHERE id=:owner
    """), {"owner": run.session_id}).one()
    return Locked(hold, daily, run, call, rows, now, expired)


def postpone(conn, ctx, reason, until, increment=0):
    conn.execute(text("""
        UPDATE reviews SET status='pending',claim_id=NULL,lease_until=NULL,wait_reason=:reason,
               next_attempt_at=:until,budget_waits=budget_waits+:increment WHERE claim_id=:claim
    """), dict(claim=ctx.rows[0].claim_id, until=until, reason=reason, increment=increment))
    advance(conn, ctx.run.id)


def stop_run(conn, ctx, reason):
    status = "budget_exceeded" if reason in ("run_budget", "daily_budget") else "failed"
    fail_remaining(conn, ctx.run.id, reason, status)


def reserve(engine, batch, provider):
    with engine.begin() as conn:
        ctx = lock(conn, batch, opening=True)
        if not ctx or not ctx.valid:
            return False
        run, day = ctx.run, ctx.daily
        reason = ctx.stop(provider)
        if reason:
            stop_run(conn, ctx, reason)
            return False
        if ctx.hold.retry_at and ctx.hold.retry_at > ctx.now:
            postpone(conn, ctx, "provider_retry", ctx.hold.retry_at)
            return False
        if (day.used_calls + day.reserved_calls >= provider.limits.per_day
                or run.reserved_calls + run.used_calls >= min(run.call_limit, provider.limits.per_run)
                or conn.scalar(text("SELECT count(*) FROM calls WHERE state='reserved'")) >= provider.parallelism):
            waits = ctx.rows[0].budget_waits
            if waits == len(WAIT):
                failed(conn, ctx, "budget_wait_timeout")
            else:
                postpone(conn, ctx, "budget_reserved", ctx.now + timedelta(seconds=WAIT[waits]), 1)
            return False
        repair = bool(ctx.rows[0].repair_code)
        kind = "repair" if repair else "retry" if any(r.attempts for r in ctx.rows) else "classify"
        args = dict(run=run.id, day=day.day_utc, claim=batch.claim_id, model=MODEL, prompt=run.prompt_version,
                    ids=[r.id for r in ctx.rows], repair=repair, kind=kind)
        conn.execute(text("""
            INSERT INTO calls(claim_id,run_id,budget_day,review_ids,kind,is_repair,model_version,prompt_version)
            VALUES (:claim,:run,:day,:ids,:kind,:repair,:model,:prompt)
        """), args)
        conn.execute(text("UPDATE daily_usage SET reserved_calls=reserved_calls+1 WHERE day_utc=:day"), args)
        conn.execute(text("UPDATE runs SET reserved_calls=reserved_calls+1,revision=revision+1 WHERE id=:run"), args)
        conn.execute(text("""
            UPDATE reviews SET attempts=attempts+1,budget_waits=0,repair_used=repair_used OR :repair,
                lease_until=statement_timestamp()+interval '120 seconds' WHERE claim_id=:claim
        """), args)
        return True


def dispatch(engine, batch, provider):
    # Persist the uncertainty boundary BEFORE invoking the SDK, even on a process crash.
    with engine.begin() as conn:
        ctx = lock(conn, batch)
        if not ctx or ctx.call.sent_or_possible:
            return False
        stop = ctx.stop(provider)
        if stop or not ctx.valid or (ctx.hold.retry_at and ctx.hold.retry_at > ctx.now):
            close(conn, ctx, Outcome((0, 0), stop or "not_sent"))
            if stop:
                stop_run(conn, ctx, stop)
            elif not ctx.valid:
                failed(conn, ctx, "lease_expired")
            elif any(r.attempts >= 3 for r in ctx.rows):
                failed(conn, ctx, "rate_limited")
            else:
                postpone(conn, ctx, "provider_retry", ctx.hold.retry_at)
            return False
        conn.execute(text("UPDATE calls SET sent_or_possible=true WHERE claim_id=:claim"),
                     {"claim": batch.claim_id})
        return True


def close(conn, ctx, outcome):
    unknown = outcome.usage is None
    before, after = outcome.usage or (None, None)
    args = dict(claim=ctx.call.claim_id, run=ctx.run.id, day=ctx.call.budget_day,
                used=int(ctx.call.sent_or_possible), tokens=sum(outcome.usage or ()), unknown=int(unknown),
                missing=unknown, before=before, after=after, error=outcome.error or ("usage_unknown" if unknown else None),
                violations=Jsonb(outcome.violations))
    updated = conn.execute(text("""
        UPDATE calls SET state='closed', finished_at=clock_timestamp(),
            duration_ms=greatest(0,extract(epoch FROM clock_timestamp()-started_at)*1000)::bigint,
            input_tokens=:before,output_tokens=:after,error_type=:error,usage_unknown=:missing,violations=:violations
        WHERE claim_id=:claim AND state='reserved'
    """), args)
    if updated.rowcount != 1:
        raise RuntimeError("reservation_not_open")
    for table, condition in (("daily_usage", "day_utc=:day"), ("runs", "id=:run")):
        conn.execute(text(f"""
            UPDATE {table} SET reserved_calls=reserved_calls-1,used_calls=used_calls+:used,
              confirmed_tokens=confirmed_tokens+:tokens,unknown_calls=unknown_calls+:unknown
            WHERE {condition}
        """), args)
    if unknown:
        conn.execute(text("""
            UPDATE usage_hold SET unresolved=unresolved+1,reconciliation=reconciliation || :entry
        """), {"entry": Jsonb({str(ctx.call.claim_id): {"day": ctx.call.budget_day.isoformat(),
                                                        "resolved_at": None}})})
    if outcome.error == "payment_required":
        conn.execute(text("UPDATE usage_hold SET payment_required=true"))


def failed(conn, ctx, error):
    conn.execute(text("""
        UPDATE reviews SET status='failed',error_type=:error,claim_id=NULL,lease_until=NULL,
            finished_at=clock_timestamp() WHERE claim_id=:claim
    """), dict(error=error, claim=ctx.rows[0].claim_id))
    advance(conn, ctx.run.id, error)


def retry_rows(conn, ctx, outcome, remaining):
    codes = {v["review_id"]: v["code"] for v in outcome.violations}
    delay = 0
    transient = outcome.error in ("rate_limited", "provider_error")
    if transient:
        delay = max(outcome.retry_after, random.uniform(0, min(30, 2**max(r.attempts for r in remaining))))
    retry_at = ctx.now + timedelta(seconds=delay)
    if outcome.error == "rate_limited":
        conn.execute(text("UPDATE usage_hold SET retry_at=greatest(retry_at,:next)"), {"next": retry_at})
    terminal = None
    for row in remaining:
        code = codes.get(str(row.id), outcome.error)
        repair = code if code in REPAIR_CODES else row.repair_code
        split = code == "input_too_large" and outcome.usage == (0, 0) and len(ctx.rows) > 1
        again = row.attempts < 3 and (transient or split or code in REPAIR_CODES)
        error = None
        if not again:
            terminal = error = "invalid_output" if code in REPAIR_CODES else code
        cap = 1 if repair else (len(ctx.rows)+1)//2 if split else row.batch_cap
        conn.execute(text("""
            UPDATE reviews SET status=:status,claim_id=NULL,lease_until=NULL,error_type=:error,
                next_attempt_at=:next,wait_reason=:wait,repair_code=:repair,batch_cap=:cap,
                finished_at=CASE WHEN :done THEN clock_timestamp() END WHERE id=:id
        """), dict(id=row.id, status="pending" if again else "failed", error=error,
                   next=retry_at, wait="provider_retry" if transient and again else None,
                   repair=repair, cap=cap, done=not again))
    advance(conn, ctx.run.id, terminal)


def finish(engine, batch, outcome):
    with engine.begin() as conn:
        ctx = lock(conn, batch)
        if not ctx or not ctx.call.sent_or_possible or not ctx.valid:
            return False
        close(conn, ctx, outcome)
        if ctx.expired:
            stop_run(conn, ctx, "session_expired")
            return True
        store_results(conn, batch, outcome.accepted, "live")
        accepted = {item.row_id for item in outcome.accepted}
        remaining = [row for row in ctx.rows if row.source_row not in accepted]
        if outcome.error == "payment_required" or ctx.hold.payment_required:
            stop_run(conn, ctx, "payment_required")
        elif outcome.usage is None or ctx.hold.unresolved:
            stop_run(conn, ctx, "usage_unknown")
        elif outcome.error in ("configuration_unavailable", "model_mismatch"):
            stop_run(conn, ctx, "configuration_unavailable")
        elif remaining:
            retry_rows(conn, ctx, outcome, remaining)
        else:
            advance(conn, batch.run_id)
        return True


def expire(engine):
    # Only reclaim expired reservations. An uncertain dispatch must never be resubmitted.
    from .worker import Claim

    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT run_id,claim_id,array_agg(id) AS ids FROM reviews
            WHERE status='processing' AND lease_until<=clock_timestamp()
              AND run_id IN (SELECT id FROM runs WHERE mode='live') GROUP BY run_id,claim_id
        """)).all()
    for row in rows:
        with engine.begin() as conn:
            batch = Claim(row.run_id, row.claim_id, conn.execute(text(
                "SELECT id FROM reviews WHERE id=ANY(:ids)"), {"ids": row.ids}).all())
            ctx = lock(conn, batch)
            if not ctx or ctx.valid:
                continue
            if ctx.call.sent_or_possible:
                close(conn, ctx, Outcome(None, "lease_expired"))
                stop_run(conn, ctx, "usage_unknown")
            else:
                close(conn, ctx, Outcome((0, 0), "lease_expired"))
                failed(conn, ctx, "lease_expired")
