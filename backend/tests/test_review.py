"""Regression cases for the 7B queue and accounting review."""
import os
from decimal import Decimal

import pytest

from backend import reconcile
from backend.app import budget, worker
from backend.tests.test_live import (DATA, counters, execute, query, race, response,
                                     sandbox_key, setup, start)
from backend.tests.test_recovery import expire
from backend.tests.test_runs import start as demo_start
from backend.tests.test_sessions import scenario

pytestmark = [pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL"),
              pytest.mark.usefixtures("sandbox_key")]


@pytest.mark.parametrize("flag,reason", [
    ("unresolved=1", "usage_unknown"), ("review_required=true", "usage_unknown"),
    ("payment_required=true", "payment_required"), ("review_required=false", None),
])
@pytest.mark.parametrize("cooling", [True, False])
def test_claim_gates(scenario, flag, reason, cooling):
    provider, requests = setup()

    async def case(a, b, db):
        await start(a)
        retry = "now()+interval '60 seconds'" if cooling else "NULL"
        execute(db, f"UPDATE usage_hold SET {flag},retry_at={retry}")
        claim = worker.claim(db, provider)
        assert bool(claim) == (not cooling and reason is None)
        status = "failed" if reason else "pending" if cooling else "processing"
        assert query(db, "SELECT DISTINCT status,error_type,attempts FROM reviews") == [(status, reason, 0)]
        assert not requests and not query(db, "SELECT * FROM calls")
    scenario(case, provider)


@pytest.mark.parametrize("recovered", [False, True])
def test_late_usage_once_original_day(scenario, monkeypatch, recovered):
    provider, requests = setup(response())

    async def case(a, b, db):
        await start(a)
        batch = worker.claim(db, provider)
        yesterday = query(db, "SELECT (now() AT TIME ZONE 'UTC')::date-1")[0][0]
        with monkeypatch.context() as m:
            m.setattr(budget, "reservation_day", lambda conn: yesterday)
            assert budget.reserve(db, batch, provider)
            assert budget.dispatch(db, batch, provider)
        answer = provider.generate(batch, provider.payload(batch))
        expire(db)
        if recovered:
            worker.recover(db, provider)
            assert counters(db) == [(1, 0, 0, 1)]
        assert race(lambda _: budget.finish(db, batch, answer), [1, 2]) == [False, False]
        assert len(requests) == 1
        assert query(db, "SELECT day_utc FROM daily_usage") == [(yesterday,)]
        assert counters(db) == [(1, 0, 1029, int(recovered))]
        assert query(db, "SELECT DISTINCT status,validated_output,claim_id FROM reviews") == [
            ("failed", None, None)]
        assert reconcile.status(db)["unresolved"] == int(recovered)
        if recovered:
            with pytest.raises(reconcile.Refused, match="conflicting_resolution"):
                reconcile.resolve(db, batch.claim_id, Decimal(1), 2, checked=True)
            assert reconcile.resolve(db, batch.claim_id, Decimal(1), None, checked=True) == "resolved"
            assert reconcile.status(db)["review_required"]
            assert not budget.finish(db, batch, answer)
        assert query(db, "SELECT used_calls,reserved_calls,confirmed_tokens FROM runs") == [(1, 0, 1029)]
        assert counters(db) == [(1, 0, 1029, int(recovered))]
    scenario(case, provider)


def test_wrong_operation_cannot_clear_hold(scenario):
    provider, requests = setup()

    async def case(a, b, db):
        await start(a)
        batch = worker.claim(db, provider)
        assert budget.reserve(db, batch, provider) and budget.dispatch(db, batch, provider)
        expire(db)
        assert worker.claim(db, provider) is None
        assert counters(db) == [(1, 0, 0, 1)]
        execute(db, "DELETE FROM calls")
        with pytest.raises(reconcile.Refused, match="call_not_reconcilable"):
            reconcile.resolve(db, batch.claim_id, Decimal(1), 1, checked=True)
        assert reconcile.status(db)["unresolved"] == 1
        assert counters(db) == [(1, 0, 0, 1)] and not requests
    scenario(case, provider)


@pytest.mark.parametrize("size", [2001, 4001])
def test_bad_row_cannot_block_queue(scenario, size):
    async def case(a, b, db):
        await demo_start(a, DATA)
        execute(db, f"UPDATE reviews SET original_text=repeat('x',{size}) WHERE source_row=2")
        assert worker.process_one(db)
        assert query(db, "SELECT status,error_type FROM reviews ORDER BY source_row") == [
            ("failed", "input_too_large"), ("succeeded", None)]
        assert query(db, "SELECT status FROM runs") == [("partial",)]
    scenario(case)


@pytest.mark.parametrize("raised", [True, False])
def test_invalid_ids_release_claim(scenario, monkeypatch, raised):
    def invalid(batch):
        raise ValueError("invalid_ids")

    async def case(a, b, db):
        await demo_start(a, DATA)
        if raised:
            monkeypatch.setattr(worker, "evaluate", invalid)
            assert worker.process_one(db)
        else:
            batch = worker.claim(db)
            result = worker.evaluate(batch)
            assert worker.finish(db, batch, result.model_copy(update={"items": result.items[:1]}))
        assert query(db, "SELECT DISTINCT status,error_type,claim_id,lease_until FROM reviews") == [
            ("failed", "invalid_ids", None, None)]
        assert not worker.claim(db)
    scenario(case)


def test_expired_demo_claims_free_capacity_without_maintenance(scenario):
    async def case(a, b, db):
        await demo_start(a, DATA)
        await demo_start(b, DATA)
        assert worker.claim(db) and worker.claim(db)
        expire(db)
        worker.claim(db)
        assert query(db, "SELECT DISTINCT status,claim_id FROM reviews") == [("pending", None)]
    scenario(case)
