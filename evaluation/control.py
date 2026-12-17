"""One local, locked first_only experiment. No scoring or HTTP entry point."""

import argparse
import json
import os
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import text

from backend import m02
from backend.app import budget, runs, sessions, worker
from backend.app.classification import CallLimits
from backend.app.database import make_engine
from backend.app.import_api import Confirmation
from backend.app.imports import Options, preview
from backend.app.mozg import Dataset, REPAIR_CODES, _ChatCompletions
from backend.app.queue_state import fail_remaining

from .corpus import BASE, check, digest, load_split, manifest, read_json, verify, write_json
from .experiment import capture

LOCK = BASE / "gold.lock.json"
LOCK_HASH = "2f663d73327fe10504431d6dc5c8d3c909cc9fa30dc235ab7b7e9814efe4f7b1"
CONTROL_LOCK = BASE / "gold.7b.lock.json"
CSV = BASE / "data/control.csv"
PRIMARY, REPAIRS = 16, 4
LIMIT = PRIMARY + REPAIRS
APPROVE = "--approve-one-control-run"


def require(condition, code):
    if not condition:
        raise m02.Refused(code)


def plan():
    require(digest(LOCK.read_bytes()) == LOCK_HASH, "lock_changed")
    previous = read_json(LOCK)
    check()
    current = manifest()
    for path, sha in previous["files"].items():
        if path.startswith(("data/", "gold/", "taxonomy/", "prompts/", "samples/")) or path == "json_schema":
            require(current["files"].get(path) == sha, "protected_file_changed")
    dataset = Dataset("control.first_only.v1", previous["files"]["data/control.csv"], "text", ",")
    data = CSV.read_bytes()
    require(digest(data) == dataset.digest, "dataset_not_allowed")
    today = datetime.now(timezone.utc).date()
    options = Options(column="text", delimiter=",", duplicate_policy="first_only",
                      period_from=today, period_to=today)
    result = preview("control.csv", data, options, mode="live")
    rows = [(r["source_row"], r["original_text"]) for r in result["rows"] if r["status"] == "eligible"]
    require(result["can_confirm"] and len(rows) == 80 and result["row_count"] == 90
            and result["duplicate_count"] == 10, "unexpected_population")
    batches = [rows[i:i+5] for i in range(0, len(rows), 5)]
    require(len(batches) == PRIMARY and all(sum(len(s) for _, s in b) <= 4000 for b in batches),
            "unexpected_batches")
    proof = Confirmation(**options.model_dump(), request_id=uuid4(), fingerprint=result["fingerprint"],
                         expected_mode="live", data_confirmed="true")
    return current, dataset, data, result, proof, batches


def approved_lock():
    require(CONTROL_LOCK.is_file(), "control_lock_required")
    lock = read_json(CONTROL_LOCK)
    verify(lock)
    return lock


def status(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            SELECT h.control_run_id, h.unresolved, h.review_required, h.payment_required,
                   coalesce(h.retry_at>clock_timestamp(),false) AS cooling_down,
                   r.status, r.stop_reason, r.used_calls, r.reserved_calls, r.unknown_calls,
                   coalesce(d.used_calls,0) AS today_used, coalesce(d.reserved_calls,0) AS today_reserved
            FROM usage_hold h LEFT JOIN runs r ON r.id=h.control_run_id
            LEFT JOIN daily_usage d ON d.day_utc=(clock_timestamp() AT TIME ZONE 'UTC')::date
        """)).mappings().one())


def admit(engine, provider, data, result, proof):
    dataset = provider.approve(data, proof.column, result)
    require(provider.configured() and min(provider.limits.per_run, provider.limits.per_day) > 0,
            "configuration_unavailable")
    owner = uuid4()
    ttl = int(os.getenv("SESSION_TTL_HOURS", "24"))
    require(ttl > 0, "invalid_ttl")
    with engine.begin() as conn:
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
        require(hold.control_run_id is None, "control_already_used")
        require(not (hold.unresolved or hold.review_required or hold.payment_required), "usage_hold")
        require(not hold.retry_at or hold.retry_at <= conn.scalar(text("SELECT clock_timestamp()")),
                "provider_cooldown")
        day = budget.open_day(conn)
        require(not (day.used_calls or day.reserved_calls), "use_separate_utc_day")
        require(not conn.scalar(text("""
            SELECT EXISTS (SELECT FROM runs WHERE mode='live' AND status IN ('queued','running'))
        """)), "live_run_active")
        conn.execute(text("""
            INSERT INTO sessions(id,token_hash,created_at,expires_at)
            VALUES (:owner,:token,now(),now()+:ttl)
        """), dict(owner=owner, token=sessions.token_hash(secrets.token_urlsafe(32)), ttl=timedelta(hours=ttl)))
        run = runs.create_run(conn, owner, proof, result, provider, dataset)
        conn.execute(text("UPDATE usage_hold SET control_run_id=:id"), {"id": run["run_id"]})
        return run["run_id"], day.day_utc


def next_call(engine, run_id, day, provider, batches):
    with engine.begin() as conn:
        ctx = budget.lock_run(conn, run_id, opening=True)
        if not ctx:
            return None
        reason = ctx.stop(conn, provider)
        if reason or ctx.daily.day_utc != day:
            budget.stop_run(conn, ctx, reason or "daily_budget")
            return None
        batch = worker.claim(conn, provider, only_run=run_id)
        if not batch:
            budget.stop_run(conn, ctx, "queue_unavailable")
            return None
        index = ctx.run.used_calls
        actual = [(r.source_row, r.original_text) for r in batch.rows]
        if index < PRIMARY:
            valid = actual == batches[index] and all(r.repair_code is None for r in batch.rows)
        else:
            valid = (index < LIMIT and len(actual) == 1 and batch.rows[0].repair_code in REPAIR_CODES
                     and any(actual[0] in b for b in batches))
        if not valid:
            budget.stop_run(conn, ctx, "unexpected_batch")
            return None
        payload = provider.payload(batch)
        require(payload["model"] == "openai/gpt-6-luna" and payload["max_tokens"] == 1200*len(actual),
                "invalid_payload")
        if not budget.reserve(conn, batch, provider) or not budget.dispatch(conn, batch, provider):
            raise m02.Refused("dispatch_refused")
        require(budget.reservation_day(conn) == day, "budget_day_changed")
        return batch, payload


def stop(engine, run_id, reason):
    with engine.begin() as conn:
        ctx = budget.lock_run(conn, run_id)
        if ctx and ctx.call:
            require(not ctx.valid, "wait_for_lease")
            budget.recover_run(conn, ctx, None)
        elif ctx:
            fail_remaining(conn, run_id, reason)


def generate(engine, provider, run_id, day, batches):
    for _ in range(LIMIT):
        call = next_call(engine, run_id, day, provider, batches)
        if call is None:
            return
        batch, payload = call
        outcome = provider.generate(batch, payload)
        if not budget.finish(engine, batch, outcome):
            require(status(engine)["status"] in ("failed", "partial", "completed"), "check_lease")
            return
        if outcome.error in ("provider_error", "rate_limited", "input_too_large"):
            # Transport retries and re-batching are outside this experiment.
            stop(engine, run_id, outcome.error)
            return
        state = status(engine)
        if state["status"] in ("failed", "partial", "completed"):
            return
        if state["used_calls"] >= min(provider.limits.per_run, provider.limits.per_day):
            break
        if not isinstance(provider.transport, httpx.MockTransport):
            time.sleep(61)
    with engine.begin() as conn:
        ctx = budget.lock_run(conn, run_id)
        if ctx:
            budget.stop_run(conn, ctx, "run_budget")


def save(engine, lock, out):
    state = status(engine)
    run_id = state["control_run_id"]
    require(run_id and state["status"] in ("completed", "partial", "failed"), "no_terminal_run")
    snapshot = capture(engine, run_id, "control", load_split("control"), lock)
    snapshot["meta"]["transport"] = ("mock" if snapshot["meta"]["dataset_version"] == "control.mock.v1"
                                     else "operator_http")
    with engine.connect() as conn:
        calls = conn.execute(text("""
            SELECT kind, budget_day, claim_id, input_tokens, output_tokens, usage_unknown,
                   error_type, duration_ms, cardinality(review_ids) AS size
            FROM calls WHERE run_id=:run AND sent_or_possible ORDER BY started_at,claim_id
        """), {"run": run_id}).mappings().all()
    snapshot["calls"] = [dict(c, budget_day=str(c["budget_day"]), claim_id=str(c["claim_id"])) for c in calls]
    snapshot["meta"]["operator_sha256"] = digest(Path(__file__).read_bytes())
    write_json(out, snapshot)
    print(json.dumps(dict(run_id=str(run_id), status=state["status"], stop_reason=state["stop_reason"],
                          usage=snapshot["usage"], snapshot_file_sha256=digest(out.read_bytes()))))
    return 0 if state["status"] == "completed" and not state["unknown_calls"] else 2


def main(args=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--plan", action="store_true")
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--recover", action="store_true")
    actions.add_argument(APPROVE, action="store_true")
    parser.add_argument("--out", type=Path)
    opt = parser.parse_args(args)
    engine = None
    try:
        current, dataset, data, result, proof, batches = plan()
        if opt.plan:
            print(json.dumps(dict(rows=result["row_count"], eligible=result["eligible_count"],
                                  excluded_duplicates=result["duplicate_count"], primary=len(batches),
                                  repair_limit=REPAIRS, call_limit=LIMIT, parallelism=1,
                                  sizes=[len(b) for b in batches],
                                  characters=[sum(len(s) for _, s in b) for b in batches],
                                  sha256=dataset.digest, bundle_sha256=current["sha256"],
                                  operator_sha256=digest(Path(__file__).read_bytes()))))
            return 0
        if not opt.status:
            lock = approved_lock()
        require(os.getenv("POSTGRES_HOST", "127.0.0.1") == "127.0.0.1", "local_database_required")
        engine = make_engine()
        state = status(engine)
        if opt.status:
            print(json.dumps(state, default=str))
            return 0
        require(opt.out and not opt.out.exists() and opt.out.parent.is_dir(), "new_output_path_required")
        if opt.recover:
            require(state["control_run_id"], "no_control_run")
            stop(engine, state["control_run_id"], "operator_interrupted")
            return save(engine, lock, opt.out)
        require(opt.approve_one_control_run and not state["control_run_id"], "control_already_used")
        require(not any(state[k] for k in ("unresolved", "review_required", "payment_required",
                                           "cooling_down", "today_used", "today_reserved")), "budget_unavailable")
        os.environ["MOZG_API_KEY"] = m02.read_key()
        try:
            with m02.operator_transport() as transport:
                if isinstance(transport, httpx.MockTransport):
                    dataset = replace(dataset, version="control.mock.v1")
                provider = _ChatCompletions(transport=transport, datasets=(dataset,), parallelism=1,
                                            limits=CallLimits(per_run=LIMIT, per_day=LIMIT))
                run_id, day = admit(engine, provider, data, result, proof)
                print(json.dumps(dict(run_id=str(run_id), split="control")), flush=True)
                generate(engine, provider, run_id, day, batches)
        finally:
            os.environ.pop("MOZG_API_KEY", None)
        return save(engine, lock, opt.out)
    except m02.Refused as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("control_interrupted_check_status", file=sys.stderr)
    finally:
        if engine is not None:
            engine.dispose()
    return 1


if __name__ == "__main__":
    sys.exit(main())
