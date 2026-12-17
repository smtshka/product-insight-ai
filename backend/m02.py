"""Local operator command. Only the explicit paid flag opens a network transport."""

import getpass
import json
import os
import secrets
import sys
import warnings
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import httpx
from sqlalchemy import text

from backend.app import budget, runs, sessions, worker
from backend.app.catalog import ROOT
from backend.app.classification import CallLimits
from backend.app.database import make_engine
from backend.app.errors import ApiError
from backend.app.import_api import Confirmation
from backend.app.imports import Options, preview
from backend.app.mozg import M02, _ChatCompletions

FILE = ROOT / "evaluation/data/m02.csv"
APPROVAL = "--approve-one-paid-request"


class Refused(Exception):
    pass


def read_input():
    data = FILE.read_bytes()
    if sha256(data).hexdigest() != M02.digest:
        raise Refused("dataset_not_allowed")
    today = datetime.now(timezone.utc).date()
    options = Options(column=M02.column, delimiter=M02.delimiter, period_from=today, period_to=today)
    result = preview(FILE.name, data, options, mode="live")
    if not result["can_confirm"] or result["eligible_count"] != 3 or result["row_count"] != 3:
        raise Refused("invalid_batch")
    proof = Confirmation(**options.model_dump(), request_id=uuid4(), fingerprint=result["fingerprint"],
                         expected_mode="live", data_confirmed="true")
    return data, result, proof


class _Operator(_ChatCompletions):
    def __init__(self, transport):
        super().__init__(transport=transport, datasets=(M02,), parallelism=1,
                         limits=CallLimits(per_run=1, per_day=1))


def reserve_once(engine, provider):
    data, result, proof = read_input()
    dataset = provider.approve(data, proof.column, result)
    if not provider.configured() or min(provider.limits.per_run, provider.limits.per_day) != 1:
        raise Refused("configuration_unavailable")
    owner = uuid4()
    ttl = int(os.getenv("SESSION_TTL_HOURS", "24"))
    if ttl <= 0:
        raise Refused("configuration_unavailable")
    with engine.begin() as conn:
        # The same lock serializes recovery, manual reconciliation and other sends.
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
        if hold.m02_run_id is not None:
            raise Refused("m02_already_used")
        if hold.unresolved or hold.review_required or hold.payment_required:
            raise Refused("usage_hold")
        # Acquire shared rows before the new run. Only this transaction can see
        # the new run, reviews and call until the dispatch boundary is committed.
        day = budget.open_day(conn)
        if day.used_calls or day.reserved_calls:
            raise Refused("budget_unavailable")
        # No browser receives this session. Its deletion cannot reset the grant.
        conn.execute(text("""
            INSERT INTO sessions(id,token_hash,created_at,expires_at)
            VALUES (:owner,:token,now(),now()+:ttl)
        """), dict(owner=owner, token=sessions.token_hash(secrets.token_urlsafe(32)), ttl=timedelta(hours=ttl)))
        run = runs.create_run(conn, owner, proof, result, provider, dataset)
        batch = worker.claim(conn, provider, only_run=run["run_id"])
        if not batch:
            raise Refused("queue_unavailable")
        expected = [(r["source_row"], r["original_text"]) for r in result["rows"]]
        if ([(r.source_row, r.original_text) for r in batch.rows] != expected
                or any(r.repair_code is not None for r in batch.rows)):
            raise Refused("invalid_batch")
        payload = provider.payload(batch)
        if payload["model"] != "openai/gpt-6-luna" or payload["max_tokens"] != 3600:
            raise Refused("invalid_payload")
        if not budget.reserve(conn, batch, provider) or not budget.dispatch(conn, batch, provider):
            raise Refused("budget_unavailable")
        if day.day_utc != budget.reservation_day(conn):
            raise Refused("budget_day_changed")
        conn.execute(text("UPDATE usage_hold SET m02_run_id=:id"), {"id": batch.run_id})
    return batch, payload


def status(engine):
    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT h.m02_run_id AS run_id, h.review_required, h.payment_required,
                   r.status,r.mode,r.stop_reason,r.used_calls,r.reserved_calls,r.confirmed_tokens,
                   c.claim_id,c.budget_day,c.state,c.kind,c.model_version,c.input_tokens,c.output_tokens,
                   c.input_tokens + c.output_tokens AS total_tokens,c.usage_unknown,c.error_type,
                   (SELECT jsonb_agg(jsonb_build_object('row',v.source_row,'status',v.status,
                        'reason',v.current_reason,'keys',ARRAY(
                            SELECT concat_ws('/',i.category,i.subcategory,i.entity)
                            FROM review_issues ri JOIN issues i ON i.id=ri.issue_id
                            WHERE ri.review_id=v.id ORDER BY i.category,i.subcategory,i.entity
                        )) ORDER BY v.source_row) FROM reviews v WHERE v.run_id=r.id) AS rows
            FROM usage_hold h LEFT JOIN runs r ON r.id=h.m02_run_id
            LEFT JOIN calls c ON c.run_id=r.id
        """)).mappings().one()
    return dict(row, consumed=row["run_id"] is not None, split="smoke")


def run_once(engine, *, approved=False, transport):
    if approved is not True:
        raise Refused("approval_required")
    provider = _Operator(transport)
    batch, payload = reserve_once(engine, provider)
    # No transaction spans the external request. Never loop or replay this call.
    outcome = provider.generate(batch, payload)
    if not budget.finish(engine, batch, outcome):
        raise Refused("check_status")
    return status(engine)


def read_key():
    if not sys.stdin.isatty():
        raise Refused("terminal_required")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("MOZG_API_KEY: ").strip()
    if not key:
        raise Refused("key_required")
    return key


def operator_transport():
    return httpx.HTTPTransport(retries=0, trust_env=False)


def main(args):
    engine = None
    try:
        if args not in (["--status"], [APPROVAL]):
            raise Refused("approval_required")
        engine = make_engine()
        if args == ["--status"]:
            report = status(engine)
        else:
            if status(engine)["consumed"]:
                raise Refused("m02_already_used")
            read_input()
            os.environ["MOZG_API_KEY"] = read_key()
            try:
                with operator_transport() as transport:
                    report = run_once(engine, approved=True, transport=transport)
            finally:
                os.environ.pop("MOZG_API_KEY", None)
        print(json.dumps(report, default=str))
        if args == [APPROVAL] and (report["status"] != "completed" or report["usage_unknown"]):
            return 1
        return 0
    except (Refused, ApiError) as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("m02_interrupted_check_status", file=sys.stderr)
    finally:
        if engine is not None:
            engine.dispose()
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
