"""One exceptional operator admission after the reconciled credential failure."""
import argparse
import json
import os
import secrets
import sys
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text

from backend import m02
from backend.app import budget, runs, sessions
from backend.app.classification import CallLimits
from backend.app.database import make_engine
from backend.app.mozg import _ChatCompletions

from . import control
from .control import require
from .corpus import BASE, digest, load_split, write_json
from .experiment import capture

DAY = date(2026, 12, 18)
ORIGINAL = UUID("f0206e4a-0936-4e66-b717-a85de0856d30")
CLAIM = UUID("e8a9f0b3-39a8-4769-a37f-452cef0d751e")
ARCHIVE = BASE.parent / ".local/control/run.json"
ARCHIVE_HASH = "8acb92742b2b7781991de88496eda57f4429369d6e4b3232a0c0b6d6edc751ee"
LOCK_HASH = "eb3c4198fa98f35147e263d4131c8b5ea76da7e79014d8efd1a73c7a46e63ab3"
EXTRA = 19
TOTAL = 20
APPROVE = "--approve-one-control-retry"


def status(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            SELECT h.control_run_id, h.control_retry_run_id, h.unresolved, h.review_required,
                   h.payment_required, coalesce(h.retry_at>clock_timestamp(),false) AS cooling_down,
                   (clock_timestamp() AT TIME ZONE 'UTC')::date AS today,
                   d.used_calls AS day_used, d.reserved_calls AS day_reserved,
                   r.status, r.stop_reason, r.used_calls, r.reserved_calls
            FROM usage_hold h LEFT JOIN daily_usage d ON d.day_utc=:day
            LEFT JOIN runs r ON r.id=h.control_retry_run_id
        """), {"day": DAY}).mappings().one())


def check_admission(conn, dataset):
    # Rechecked under the same locks as create_run. Never reset a budget or a hold.
    hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
    require(not hold.control_retry_run_id, "control_retry_already_used")
    require(hold.control_run_id == ORIGINAL, "wrong_original_run")
    require(budget.reservation_day(conn) == DAY, "retry_day_expired")
    require(not (hold.unresolved or hold.review_required or hold.payment_required), "usage_hold")
    require(not hold.retry_at or hold.retry_at <= conn.scalar(text("SELECT clock_timestamp()")),
            "provider_cooldown")
    entry = hold.reconciliation.get(str(CLAIM), {})
    require(entry.get("run_id") == str(ORIGINAL) and entry.get("day") == DAY.isoformat()
            and entry.get("resolved_at") and entry.get("credits") == "0", "zero_charge_not_reconciled")
    args = dict(day=DAY, run=ORIGINAL, claim=CLAIM, digest=dataset.digest, version=dataset.version)
    day = conn.execute(text("SELECT * FROM daily_usage WHERE day_utc=:day FOR UPDATE"), args).one_or_none()
    require(day and day.used_calls == 1 and not day.reserved_calls
            and day.confirmed_tokens < budget.DAY_THRESHOLD, "unexpected_day_usage")
    require(conn.scalar(text("""
        SELECT id FROM runs WHERE id=:run AND status='failed' AND mode='live'
          AND dataset_hash=:digest AND dataset_version=:version AND duplicate_policy='first_only'
          AND eligible_count=80 AND used_calls=1 AND reserved_calls=0 AND unknown_calls=1
          AND stop_reason='usage_unknown'
          AND NOT EXISTS (SELECT FROM reviews WHERE run_id=:run AND validated_output IS NOT NULL)
        FOR UPDATE
    """), args), "original_run_mismatch")
    require(conn.scalar(text("""
        SELECT claim_id FROM calls WHERE run_id=:run AND claim_id=:claim AND budget_day=:day
          AND state='closed' AND sent_or_possible AND usage_unknown AND kind='classify'
          AND error_type='configuration_unavailable' AND cardinality(review_ids)=5 FOR UPDATE
    """), args), "original_call_mismatch")
    require(not conn.scalar(text("""
        SELECT EXISTS (SELECT FROM runs WHERE mode='live' AND
                        (status IN ('queued','running') OR reserved_calls>0))
    """)), "live_run_active")


def admit(engine, provider, data, result, proof):
    dataset = provider.approve(data, proof.column, result)
    require(provider.configured() and provider.parallelism == 1
            and 0 < provider.limits.per_run <= EXTRA and 1 < provider.limits.per_day <= TOTAL,
            "configuration_unavailable")
    owner = uuid4()
    ttl = int(os.getenv("SESSION_TTL_HOURS", "24"))
    require(ttl > 0, "invalid_ttl")
    with engine.begin() as conn:
        check_admission(conn, dataset)
        conn.execute(text("""
            INSERT INTO sessions(id,token_hash,created_at,expires_at)
            VALUES (:owner,:token,now(),now()+:ttl)
        """), dict(owner=owner, token=sessions.token_hash(secrets.token_urlsafe(32)), ttl=timedelta(hours=ttl)))
        run = runs.create_run(conn, owner, proof, result, provider, dataset)
        conn.execute(text("UPDATE usage_hold SET control_retry_run_id=:id"), {"id": run["run_id"]})
        require(budget.reservation_day(conn) == DAY, "retry_day_expired")
        return run["run_id"]


def generate(engine, provider, run_id, batches):
    limit = min(EXTRA, provider.limits.per_run, provider.limits.per_day - 1)
    for index in range(limit):
        if index and not isinstance(provider.transport, httpx.MockTransport):
            time.sleep(61)
        call = control.next_call(engine, run_id, DAY, provider, batches)
        if not call:
            return
        batch, payload = call
        outcome = provider.generate(batch, payload)
        if not budget.finish(engine, batch, outcome):
            return
        if outcome.error in ("provider_error", "rate_limited", "input_too_large"):
            control.stop(engine, run_id, outcome.error)
            return
        if status(engine)["status"] in ("failed", "partial", "completed"):
            return
    with engine.begin() as conn:
        ctx = budget.lock_run(conn, run_id)
        if ctx:
            budget.stop_run(conn, ctx, "run_budget")


def save(engine, run_id, lock, out):
    snapshot = capture(engine, run_id, "control", load_split("control"), lock)
    meta = snapshot["meta"]
    meta.update(transport="mock" if meta["dataset_version"] == "control.mock.v1" else "operator_http",
                operator_sha256=digest(Path(__file__).read_bytes()), original_run_id=str(ORIGINAL),
                original_claim_id=str(CLAIM), original_snapshot_sha256=ARCHIVE_HASH)
    with engine.connect() as conn:
        calls = conn.execute(text("""
            SELECT kind, budget_day, claim_id, input_tokens, output_tokens, usage_unknown,
                   error_type, duration_ms, cardinality(review_ids) AS size
            FROM calls WHERE run_id=:run AND sent_or_possible ORDER BY started_at,claim_id
        """), {"run": run_id}).mappings().all()
    snapshot["calls"] = [dict(c, budget_day=str(c.budget_day), claim_id=str(c.claim_id)) for c in calls]
    combined = snapshot["usage"]["used_calls"] + 1
    require(combined == len(calls) + 1 <= TOTAL, "call_count_mismatch")
    meta["combined_calls"] = combined
    write_json(out, snapshot)
    print(json.dumps(dict(run_id=str(run_id), status=meta["status"], stop_reason=meta["stop_reason"],
                          combined_calls=combined, usage=snapshot["usage"], sha256=digest(out.read_bytes()))))
    return 0 if meta["status"] == "completed" and not snapshot["usage"]["unknown_calls"] else 2


def main(args=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--recover", action="store_true")
    actions.add_argument(APPROVE, action="store_true")
    parser.add_argument("--out", type=Path)
    opt = parser.parse_args(args)
    engine = None
    try:
        require(os.getenv("POSTGRES_HOST", "127.0.0.1") == "127.0.0.1", "local_database_required")
        require(digest(control.CONTROL_LOCK.read_bytes()) == LOCK_HASH, "lock_changed")
        lock = control.approved_lock()
        engine = make_engine()
        state = status(engine)
        if opt.recover:
            require(state["control_retry_run_id"], "no_retry_run")
            require(opt.out and not opt.out.exists() and opt.out.parent.is_dir(), "new_output_path_required")
            control.stop(engine, state["control_retry_run_id"], "operator_interrupted")
            return save(engine, state["control_retry_run_id"], lock, opt.out)
        if opt.status:
            print(json.dumps(state, default=str))
            if state["control_retry_run_id"]:
                return 0
        require(not state["control_retry_run_id"], "control_retry_already_used")
        require(ARCHIVE.is_file() and digest(ARCHIVE.read_bytes()) == ARCHIVE_HASH, "original_snapshot_mismatch")
        _, dataset, data, result, proof, batches = control.plan()
        with engine.begin() as conn:
            check_admission(conn, dataset)
        if opt.status:
            print("ready: 16 primary + 3 repair, 19 additional, 20 total")
            return 0
        require(opt.out and not opt.out.exists() and opt.out.parent.is_dir(), "new_output_path_required")
        os.environ["MOZG_API_KEY"] = m02.read_key()
        try:
            with m02.operator_transport() as transport:
                if isinstance(transport, httpx.MockTransport):
                    dataset = replace(dataset, version="control.mock.v1")
                provider = _ChatCompletions(transport=transport, datasets=(dataset,), parallelism=1,
                                            limits=CallLimits(per_run=EXTRA, per_day=TOTAL))
                run_id = admit(engine, provider, data, result, proof)
                print(json.dumps(dict(run_id=str(run_id), original_run_id=str(ORIGINAL))), flush=True)
                generate(engine, provider, run_id, batches)
        finally:
            os.environ.pop("MOZG_API_KEY", None)
        return save(engine, run_id, lock, opt.out)
    except m02.Refused as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("control_retry_interrupted_check_status", file=sys.stderr)
    finally:
        if engine is not None:
            engine.dispose()
    return 1


if __name__ == "__main__":
    sys.exit(main())
