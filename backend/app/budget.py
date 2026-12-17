"""Short PostgreSQL transactions. Never keep a DB connection during a generation."""

import random
from dataclasses import dataclass
from datetime import timedelta

from psycopg.types.json import Jsonb
from sqlalchemy import text

from .database import transaction
from .mozg import M02, MODEL, REPAIR_CODES, Outcome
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

    def stop(self, conn, provider):
        if self.expired:
            return "session_expired"
        if self.hold.payment_required:
            return "payment_required"
        if self.hold.unresolved or self.hold.review_required:
            return "usage_unknown"
        # A previous dispatch can time out between maintenance passes. Fail closed
        # while it awaits recovery, even if a different run owns this reservation.
        if conn.scalar(text("""
            SELECT EXISTS (
                SELECT FROM calls c JOIN reviews r ON r.run_id=c.run_id AND r.claim_id=c.claim_id
                WHERE c.sent_or_possible AND c.state='reserved' AND r.lease_until<=clock_timestamp()
            )
        """)):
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


def open_day(conn):
    day = reservation_day(conn)
    conn.execute(text("INSERT INTO daily_usage(day_utc) VALUES (:day) ON CONFLICT DO NOTHING"), {"day": day})
    return conn.execute(text("SELECT * FROM daily_usage WHERE day_utc=:day FOR UPDATE"), {"day": day}).one()


def lock_run(conn, run_id, *, opening=False, hold=None):
    # All writers serialize first on the persistent hold. A call's day never changes.
    if hold is None:
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
    args = dict(run=run_id)
    day = conn.scalar(text("SELECT budget_day FROM calls WHERE run_id=:run AND state='reserved'"), args)
    daily = None
    if opening:
        if day is not None:
            return None
        daily = open_day(conn)
    elif day is not None:
        daily = conn.execute(text("SELECT * FROM daily_usage WHERE day_utc=:day FOR UPDATE"), {"day": day}).one()
    run = conn.execute(text("""
        SELECT * FROM runs WHERE id=:run AND mode='live' AND status IN ('queued','running') FOR UPDATE
    """), args).one_or_none()
    if not run:
        return None
    call = conn.execute(text("""
        SELECT * FROM calls WHERE run_id=:run AND state='reserved' FOR UPDATE
    """), args).one_or_none()
    rows = conn.execute(text("""
        SELECT * FROM reviews WHERE run_id=:run AND status='processing' ORDER BY id FOR UPDATE
    """), args).all()
    if call and (call.budget_day != day or set(call.review_ids) != {r.id for r in rows}
                 or any(r.claim_id != call.claim_id for r in rows)):
        raise RuntimeError("reservation_inconsistent")
    now, expired = conn.execute(text("""
        SELECT clock_timestamp(),expires_at<=clock_timestamp() FROM sessions WHERE id=:owner
    """), {"owner": run.session_id}).one()
    return Locked(hold, daily, run, call, rows, now, expired)


def lock(conn, batch, *, opening=False, hold=None):
    ctx = lock_run(conn, batch.run_id, opening=opening, hold=hold)
    if not ctx or (not opening and not ctx.call):
        return None
    if (not ctx.rows or len(ctx.rows) != len(batch.rows)
            or any(r.claim_id != batch.claim_id for r in ctx.rows)
            or {r.id for r in ctx.rows} != {r.id for r in batch.rows}):
        return None
    return ctx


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
    with transaction(engine) as conn:
        ctx = lock(conn, batch, opening=True)
        if not ctx or not ctx.valid:
            return False
        run, day = ctx.run, ctx.daily
        reason = ctx.stop(conn, provider)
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
    with transaction(engine) as conn:
        ctx = lock(conn, batch)
        if not ctx or ctx.call.sent_or_possible:
            return False
        stop = ctx.stop(conn, provider)
        if stop or not ctx.valid or (ctx.hold.retry_at and ctx.hold.retry_at > ctx.now):
            close(conn, ctx, Outcome((0, 0), stop or "not_sent"))
            if stop:
                stop_run(conn, ctx, stop)
            elif not ctx.valid:
                requeue_lost(conn, ctx)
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
            UPDATE usage_hold SET review_required=true,unresolved=unresolved+1,reconciliation=reconciliation || :entry
        """), {"entry": Jsonb({str(ctx.call.claim_id): {"day": ctx.call.budget_day.isoformat(),
                                                        "run_id": str(ctx.run.id), "resolved_at": None}})})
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


def record_late_usage(conn, batch, entry, usage):
    """Recovery closed this claim first. Keep the original incident and credit hold."""
    if (usage is None or entry["resolved_at"] or "late_usage" in entry
            or entry.get("run_id") != str(batch.run_id)):
        return
    args = dict(day=entry["day"], run=batch.run_id, claim=batch.claim_id, tokens=sum(usage))
    conn.execute(text("SELECT day_utc FROM daily_usage WHERE day_utc=:day FOR UPDATE"), args).one()
    if not conn.scalar(text("SELECT id FROM runs WHERE id=:run FOR UPDATE"), args):
        return
    ids = conn.scalar(text("""
        SELECT review_ids FROM calls WHERE run_id=:run AND claim_id=:claim AND state='closed'
          AND budget_day=:day AND sent_or_possible AND usage_unknown AND error_type='lease_expired'
        FOR UPDATE
    """), args)
    if not ids or sorted(ids) != sorted(r.id for r in batch.rows):
        return
    conn.execute(text("UPDATE runs SET confirmed_tokens=confirmed_tokens+:tokens,revision=revision+1 WHERE id=:run"), args)
    conn.execute(text("UPDATE daily_usage SET confirmed_tokens=confirmed_tokens+:tokens WHERE day_utc=:day"), args)
    conn.execute(text("UPDATE usage_hold SET reconciliation=reconciliation || :update"),
                 {"update": Jsonb({str(batch.claim_id): dict(entry, late_usage=list(usage))})})


def finish(engine, batch, outcome):
    with engine.begin() as conn:
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
        entry = hold.reconciliation.get(str(batch.claim_id))
        if entry:
            record_late_usage(conn, batch, entry, outcome.usage)
            return False
        ctx = lock(conn, batch, hold=hold)
        if not ctx or not ctx.call.sent_or_possible:
            return False
        if not ctx.valid:
            error = "payment_required" if outcome.error == "payment_required" else "lease_expired"
            close(conn, ctx, Outcome(outcome.usage, error))
            stop_run(conn, ctx, "usage_unknown" if outcome.usage is None else error)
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
        elif outcome.usage is None or ctx.hold.unresolved or ctx.hold.review_required:
            stop_run(conn, ctx, "usage_unknown")
        elif outcome.error in ("configuration_unavailable", "model_mismatch"):
            stop_run(conn, ctx, "configuration_unavailable")
        elif remaining and ctx.run.dataset_version == M02.version:
            # One shot, including on 429, truncation or a malformed partial batch.
            stop_run(conn, ctx, outcome.error or "invalid_output")
        elif remaining:
            retry_rows(conn, ctx, outcome, remaining)
        else:
            advance(conn, batch.run_id)
        return True


def requeue_lost(conn, ctx):
    # Attempts are recorded on reservation. Count a crash during preparation once too.
    results = conn.execute(text("""
        UPDATE reviews SET attempts=attempts+:extra, claim_id=NULL, lease_until=NULL,
          status=CASE WHEN attempts+:extra>=3 THEN 'failed' ELSE 'pending' END,
          error_type=CASE WHEN attempts+:extra>=3 THEN 'lease_expired' END,
          finished_at=CASE WHEN attempts+:extra>=3 THEN clock_timestamp() END,
          wait_reason=NULL, next_attempt_at=clock_timestamp()+interval '2 seconds'
        WHERE run_id=:run AND status='processing' RETURNING status
    """), dict(run=ctx.run.id, extra=int(ctx.call is None))).scalars().all()
    advance(conn, ctx.run.id, "lease_expired" if "failed" in results else None)


def recover_run(conn, ctx, provider):
    reason = None
    if ctx.expired:
        reason = "session_expired"
    elif ctx.hold.payment_required:
        reason = "payment_required"
    elif ctx.hold.unresolved or ctx.hold.review_required:
        reason = "usage_unknown"
    elif provider is None or not provider.matches(ctx.run):
        reason = "configuration_unavailable"

    if ctx.call and ctx.call.sent_or_possible:
        if not ctx.valid:
            close(conn, ctx, Outcome(None, "lease_expired"))
            stop_run(conn, ctx, "usage_unknown")
        elif reason:
            # Keep the active reservation until the response or lease expiry.
            changed = conn.execute(text("""
                UPDATE reviews SET status='failed',error_type=:reason,wait_reason=NULL,
                    finished_at=clock_timestamp() WHERE run_id=:run AND status='pending'
            """), dict(run=ctx.run.id, reason=reason))
            if changed.rowcount:
                advance(conn, ctx.run.id, reason)
        return
    if not reason and ctx.valid:
        return
    if ctx.call:
        close(conn, ctx, Outcome((0, 0), reason or "lease_expired"))
    if reason:
        stop_run(conn, ctx, reason)
    else:
        requeue_lost(conn, ctx)


def recover(engine, provider, *, expired_only=False):
    with engine.connect() as conn:
        ids = conn.scalars(text("""
            SELECT id FROM runs WHERE mode='live' AND status IN ('queued','running')
              AND (NOT :expired_only OR EXISTS (
                  SELECT FROM reviews WHERE run_id=runs.id AND status='processing'
                  AND lease_until<=clock_timestamp()))
            ORDER BY reserved_calls DESC,id
        """), {"expired_only": expired_only}).all()
    for run_id in ids:
        with engine.begin() as conn:
            ctx = lock_run(conn, run_id)
            if ctx and (not expired_only or not ctx.valid):
                recover_run(conn, ctx, provider)
