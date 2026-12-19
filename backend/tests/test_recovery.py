"""Stage 6B. Real PostgreSQL, separate worker processes and mock HTTP only."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text

from backend import reconcile
from backend.app import budget, worker
from backend.app.main import delete_expired
from backend.app.mozg import Dataset, Outcome
from backend.tests.test_edits import edit, read
from backend.tests.test_live import (LARGE, ZERO, counters, execute, item, query, race,
                                     response, sandbox_key, setup, start)
from backend.tests.test_runs import as_csv
from backend.tests.test_sessions import scenario

pytestmark = [pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL"),
              pytest.mark.usefixtures("sandbox_key")]


def child(db, action):
    schema = query(db, "SELECT current_schema()")[0][0]
    proc = subprocess.run([sys.executable, "-m", "backend.tests.recovery_process", schema, action],
                          timeout=45, check=False)
    assert proc.returncode == (73 if action in ("reserve", "lose") else 0)


def expire(db):
    execute(db, "UPDATE reviews SET lease_until=clock_timestamp() WHERE status='processing'")


def due(db):
    execute(db, "UPDATE reviews SET next_attempt_at=clock_timestamp() WHERE status='pending'")


def test_b04_crash_before_dispatch(scenario):
    provider, requests = setup(response())

    async def case(a, b, db):
        path = await start(a)
        child(db, "reserve")
        old_id = query(db, "SELECT claim_id FROM calls")[0][0]
        child(db, "recover")
        assert counters(db) == [(0, 1, 0, 0)]
        assert not worker.claim(db, provider)
        expire(db)
        worker.recover(db, provider)
        assert counters(db) == [(0, 0, 0, 0)]
        assert query(db, "SELECT DISTINCT status,claim_id,attempts FROM reviews") == [("pending", None, 1)]
        due(db)
        new = worker.claim(db, provider)
        assert new.claim_id != old_id and budget.reserve(db, new, provider)
        stale = worker.Claim(new.run_id, old_id, new.rows)
        before = (await a.get(path)).json()
        assert not budget.finish(db, stale, Outcome((100, 5)))
        assert (await a.get(path)).json() == before
        assert budget.dispatch(db, new, provider)
        reply = provider.generate(new, provider.payload(new))
        assert budget.finish(db, new, reply)
        assert not budget.finish(db, new, reply)
        assert counters(db) == [(1, 0, 1029, 0)]
        assert len(requests) == 1 and query(db, "SELECT count(*) FROM review_issues") == [(1,)]
    scenario(case, provider)


def test_b05_lost_before_reserve(scenario):
    provider, requests = setup()

    async def case(a, b, db):
        path = await start(a)
        for i in range(1, 4):
            batch = worker.claim(db, provider)
            assert batch
            expire(db)
            assert not budget.reserve(db, batch, provider)
            worker.recover(db, provider)
            worker.recover(db, provider)
            assert query(db, "SELECT DISTINCT attempts,claim_id,lease_until FROM reviews") == [(i, None, None)]
            due(db)
        assert not worker.claim(db, provider)
        assert (await a.get(path)).json()["stop_reason"] == "lease_expired"
        assert not requests and not query(db, "SELECT * FROM calls")
    scenario(case, provider)


def test_b05_renew_then_expire(scenario):
    provider, _ = setup()

    async def case(a, b, db):
        await start(a)
        batch = worker.claim(db, provider)
        initial = query(db, "SELECT min(lease_until-started_at) FROM reviews")[0][0]
        assert 120 <= initial.total_seconds() < 122
        execute(db, "UPDATE reviews SET lease_until=clock_timestamp()+interval '108 seconds'")
        original = query(db, "SELECT min(lease_until) FROM reviews")[0][0]
        assert budget.reserve(db, batch, provider)
        renewed = query(db, "SELECT min(lease_until) FROM reviews")[0][0]
        assert 12 <= (renewed-original).total_seconds() < 14
        assert budget.dispatch(db, batch, provider)
        expire(db)
        assert not budget.finish(db, batch, Outcome((12, 8)))
        assert counters(db) == [(1, 0, 20, 0)]
        race(lambda _: worker.recover(db, provider), [1, 2])
        assert counters(db) == [(1, 0, 20, 0)]
        assert not budget.finish(db, batch, Outcome((12, 8)))
        assert reconcile.status(db)["unresolved"] == 0
        assert query(db, "SELECT DISTINCT status,error_type FROM reviews") == [("failed", "lease_expired")]
    scenario(case, provider)


def test_b06_crash_cleanup_and_owner_release(scenario):
    provider, requests = setup()

    async def case(a, b, db):
        await start(a)
        child(db, "lose")
        expire(db)
        child(db, "recover")
        call_id = query(db, "SELECT claim_id FROM calls WHERE usage_unknown")[0][0]
        assert counters(db) == [(1, 0, 0, 1)]
        execute(db, "UPDATE sessions SET expires_at=now()")
        delete_expired(db, provider)
        assert not query(db, "SELECT * FROM calls")
        child(db, "blocked")
        assert reconcile.status(db)["unresolved"] == 1
        with pytest.raises(reconcile.Refused, match="unresolved_usage"):
            reconcile.release(db, Decimal(5), approved=True)
        with pytest.raises(reconcile.Refused, match="provider_check_required"):
            reconcile.resolve(db, call_id, Decimal(1), 1029)
        with pytest.raises(reconcile.Refused, match="call_not_reconcilable"):
            reconcile.resolve(db, uuid4(), Decimal(1), 1029, checked=True)
        results = race(lambda _: reconcile.resolve(db, call_id, Decimal(1), 1029, checked=True), [1, 2])
        assert sorted(results) == ["already_resolved", "resolved"]
        assert counters(db) == [(1, 0, 1029, 1)]
        with pytest.raises(reconcile.Refused, match="conflicting"):
            reconcile.resolve(db, call_id, Decimal(2), 1029, checked=True)
        path = await start(b)
        child(db, "blocked")
        assert (await b.get(path)).json()["budget"]["on_hold"]
        assert (await b.get(path)).json()["stop_reason"] == "usage_unknown"
        with pytest.raises(reconcile.Refused, match="owner_approval"):
            reconcile.release(db, Decimal(5))
        with pytest.raises(reconcile.Refused, match="invalid_credits"):
            reconcile.release(db, Decimal(0), approved=True)
        assert reconcile.release(db, Decimal(5), approved=True) == "released"
        state = reconcile.status(db)
        assert state["reconciliation"][str(call_id)]["tokens"] == 1029
        assert not state["review_required"] and len(state["releases"]) == 1
        with pytest.raises(reconcile.Refused, match="no_hold"):
            reconcile.release(db, Decimal(5), approved=True)
        assert not requests
    scenario(case, provider)


def test_b06_two_unknown_days(scenario, monkeypatch):
    provider, _ = setup()

    async def case(a, b, db):
        paths = [await start(a), await start(b)]
        batches = [worker.claim(db, provider), worker.claim(db, provider)]
        yesterday = query(db, "SELECT (now() AT TIME ZONE 'utc')::date-1")[0][0]
        with monkeypatch.context() as m:
            m.setattr(budget, "reservation_day", lambda conn: yesterday)
            assert budget.reserve(db, batches[0], provider)
        assert budget.reserve(db, batches[1], provider)
        assert all(budget.dispatch(db, batch, provider) for batch in batches)
        assert all(race(lambda batch: budget.finish(db, batch, Outcome(None, "timeout")), batches))
        assert reconcile.status(db)["unresolved"] == 2
        reconcile.resolve(db, batches[0].claim_id, Decimal(1), 1029, checked=True)
        with pytest.raises(reconcile.Refused, match="unresolved"):
            reconcile.release(db, Decimal(3), approved=True)
        reconcile.resolve(db, batches[1].claim_id, Decimal("0.5"), None, checked=True)
        assert query(db, "SELECT used_calls,unknown_calls,confirmed_tokens FROM daily_usage ORDER BY day_utc") == [
            (1, 1, 1029), (1, 1, 0)]
        for client, path, tokens in zip((a, b), paths, (1029, 0)):
            summary = (await client.get(path)).json()
            assert summary["budget"]["confirmed_tokens"] == tokens and summary["budget"]["on_hold"]
        assert reconcile.status(db)["reconciliation"][str(batches[1].claim_id)]["tokens"] is None
        assert reconcile.release(db, Decimal(3), approved=True) == "released"
    scenario(case, provider)


def test_b07_split(scenario):
    def too_large():
        return httpx.Response(400, json={"error": {"code": "input_too_large"}, "usage": ZERO})

    data = as_csv([["text", "id"]] + [[f"Спасибо {i}", i] for i in range(5)])
    one = as_csv([["text", "id"], ["Спасибо", 1]])
    accepted = lambda n: item(n, problems=[], reason="no_complaint")
    provider, requests = setup(too_large(), response([accepted(i) for i in range(2, 5)]),
                               response([accepted(5), accepted(6)]), too_large())
    provider.datasets = tuple(Dataset("split.v1", sha256(d).hexdigest(), "text", ",") for d in (data, one))

    async def case(a, b, db):
        path = await start(a, data)
        for _ in range(3):
            assert worker.process_one(db, provider)
        assert (await a.get(path)).json()["counts"]["succeeded"] == 5
        assert [r["max_tokens"] for r in requests] == [6000, 3600, 2400]
        assert counters(db) == [(3, 0, 2058, 0)]
        single = await start(b, one)
        assert worker.process_one(db, provider)
        assert (await b.get(single)).json()["stop_reason"] == "input_too_large"
        assert len(requests) == 4 and len(query(db, "SELECT DISTINCT claim_id FROM calls")) == 4
    scenario(case, provider)


def test_b08_finite_wait(scenario):
    provider, requests = setup()
    unavailable, _ = setup()
    unavailable.datasets = ()

    async def case(a, b, db):
        execute(db, "INSERT INTO daily_usage(day_utc,used_calls) VALUES ((now() AT TIME ZONE 'utc')::date,479)")
        for index, pause in enumerate([5, 10, 20, 40, 60, 60, None]):
            a.cookies.clear()
            await start(a)
            other = worker.claim(db, provider)
            assert budget.reserve(db, other, provider)
            if not index:
                path = await start(b)
            due(db)
            batch = worker.claim(db, provider)
            assert str(batch.run_id) == path.split("/")[-1]
            before = query(db, "SELECT clock_timestamp()")[0][0]
            assert not budget.reserve(db, batch, provider)
            row = query(db, "SELECT * FROM reviews WHERE attempts=0 LIMIT 1")[0]
            assert row.claim_id is row.lease_until is None and row.attempts == 0
            assert row.budget_waits == min(index+1, 6)
            if pause:
                assert row.wait_reason == "budget_reserved" and row.status == "pending"
                assert (row.next_attempt_at-before).total_seconds() >= pause
            else:
                assert row.status == "failed" and row.error_type == "budget_wait_timeout"
            assert not budget.dispatch(db, other, unavailable)
            if index == 2:
                child(db, "recover")
        assert not worker.claim(db, provider)
        assert not requests and counters(db) == [(479, 0, 0, 0)]
    scenario(case, provider)


@pytest.mark.parametrize("successful", [True, False])
def test_b10_missing_config(scenario, successful):
    provider, requests = setup(response([item(n, problems=[], reason="no_complaint") for n in range(2, 7)]))

    async def case(a, b, db):
        path = await start(a, LARGE)
        if successful:
            assert worker.process_one(db, provider)
        child(db, "no_config")
        run, rows = await read(a, path)
        assert run["status"] == ("partial" if successful else "failed")
        assert run["mode"] == "live" and run["stop_reason"] == "configuration_unavailable"
        assert run["counts"]["succeeded"] == (5 if successful else 0)
        assert rows[7]["status"] == "failed" and not worker.process_one(db, provider)
        saved = await edit(a, path, rows[7], run["revision"], [], "no_complaint")
        assert saved["review"]["classified"] and saved["review"]["status"] == "failed"
        assert len(requests) == int(successful)
    scenario(case, provider)


@pytest.mark.parametrize("received", [False, True])
@pytest.mark.parametrize("hours", [2, 24])
def test_h03_h04_cleanup_during_generation(scenario, received, hours, monkeypatch):
    provider, requests = setup(response())
    monkeypatch.setenv("SESSION_TTL_HOURS", str(hours))

    async def case(a, b, db):
        path = await start(a)
        assert query(db, "SELECT round(extract(epoch FROM expires_at-created_at)/3600) FROM sessions")[0][0] == hours
        batch = worker.claim(db, provider)
        assert budget.reserve(db, batch, provider) and budget.dispatch(db, batch, provider)
        reply = provider.generate(batch, provider.payload(batch))
        execute(db, "UPDATE sessions SET expires_at=now()")
        assert (await a.get(path)).status_code == 401
        race(lambda cleanup: delete_expired(db, provider) if cleanup else worker.recover(db, provider), [True, False])
        assert counters(db) == [(0, 1, 0, 0)] and not worker.claim(db, provider)
        if received:
            assert budget.finish(db, batch, reply)
            assert not query(db, "SELECT id FROM reviews WHERE validated_output IS NOT NULL")
            assert query(db, "SELECT DISTINCT error_type FROM reviews") == [("session_expired",)]
        else:
            expire(db)
        race(lambda cleanup: delete_expired(db, provider) if cleanup else worker.recover(db, provider), [True, False])
        assert not query(db, "SELECT id FROM sessions")
        assert not budget.finish(db, batch, reply)
        assert counters(db) == [(1, 0, 1029 if received else 0, int(not received))]
        assert reconcile.status(db)["unresolved"] == int(not received)
        assert len(requests) == 1
    scenario(case, provider)


def compete_for_hold(db, first, second):
    """Release the first transaction only after PostgreSQL sees the second waiting."""
    locked, release = Event(), Event()
    holder = []

    def pause(conn, cursor, statement, params, context, many):
        if "FROM usage_hold FOR UPDATE" in statement and not holder:
            holder.append(conn.connection.driver_connection.info.backend_pid)
            locked.set()
            assert release.wait(10), "observer did not release the first transaction"

    event.listen(db, "after_cursor_execute", pause)
    try:
        with db.connect() as observer, ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(first)
            try:
                assert locked.wait(5)
                two = pool.submit(second)
                deadline = monotonic() + 2
                while not observer.scalar(text("""
                    SELECT EXISTS (SELECT FROM pg_locks
                                   WHERE NOT granted AND :pid = ANY(pg_blocking_pids(pid)))
                """), {"pid": holder[0]}):
                    assert monotonic() < deadline, "no competing transaction observed"
                    sleep(0.01)
            finally:
                release.set()
            return one.result(), two.result()
    finally:
        event.remove(db, "after_cursor_execute", pause)


@pytest.mark.parametrize("recovery_first", [False, True], ids=["finish-first", "recover-first"])
def test_expired_finish_vs_recovery(scenario, monkeypatch, recovery_first):
    provider, requests = setup(response())

    async def case(a, b, db):
        await start(a)
        batch = worker.claim(db, provider)
        yesterday = query(db, "SELECT (now() AT TIME ZONE 'UTC')::date-1")[0][0]
        with monkeypatch.context() as m:
            m.setattr(budget, "reservation_day", lambda conn: yesterday)
            assert budget.reserve(db, batch, provider)
        assert budget.dispatch(db, batch, provider)
        reply = provider.generate(batch, provider.payload(batch))
        expire(db)

        def finish():
            return budget.finish(db, batch, reply)

        def recover():
            return worker.recover(db, provider)

        if recovery_first:
            _, accepted = compete_for_hold(db, recover, finish)
        else:
            accepted, _ = compete_for_hold(db, finish, recover)
        assert accepted is False
        expected = [(1, 0, 1029, int(recovery_first))]
        assert counters(db) == expected
        assert reconcile.status(db)["unresolved"] == int(recovery_first)
        before = query(db, "SELECT revision,used_calls,reserved_calls,confirmed_tokens FROM runs")
        assert before[0][1:] == (1, 0, 1029)
        assert finish() is False
        recover()
        assert query(db, "SELECT revision,used_calls,reserved_calls,confirmed_tokens FROM runs") == before
        assert query(db, "SELECT state,error_type FROM calls") == [("closed", "lease_expired")]
        assert query(db, "SELECT DISTINCT status,validated_output FROM reviews") == [("failed", None)]
        assert not query(db, "SELECT * FROM review_issues")
        if recovery_first:
            assert reconcile.resolve(db, batch.claim_id, Decimal(1), 1029, checked=True) == "resolved"
            assert reconcile.status(db)["review_required"]
        assert query(db, "SELECT day_utc FROM daily_usage") == [(yesterday,)]
        assert counters(db) == expected
        assert len(requests) == 1
    scenario(case, provider)


def test_h05_lock_order_and_versions(scenario):
    provider, _ = setup(response())
    locks = []

    def observe(conn, cursor, statement, params, context, many):
        if "FOR UPDATE" in statement:
            locks.append(statement.split("FROM ")[1].split()[0])

    async def case(a, b, db):
        path = await start(a)
        assert (await a.get(path)).json()["revision"] == 0
        batch = worker.claim(db, provider)
        assert (await a.get(path)).json()["revision"] == 1
        event.listen(db, "before_cursor_execute", observe)
        expected = ["usage_hold", "daily_usage", "runs", "calls", "reviews"]
        assert budget.reserve(db, batch, provider) and locks == expected
        assert budget.dispatch(db, batch, provider) and locks == expected*2
        assert (await a.get(path)).json()["revision"] == 2
        reply = provider.generate(batch, provider.payload(batch))
        assert budget.finish(db, batch, reply) and locks == expected*3
        event.remove(db, "before_cursor_execute", observe)
        assert not budget.finish(db, batch, reply)
        run, rows = await read(a, path)
        assert run["revision"] == 3
        change = await edit(a, path, rows[2], 3, [], "ambiguous")
        assert change["revision"] == 4
        conflict = await edit(a, path, rows[2], 3, [], "no_complaint", 409)
        assert conflict["error"]["current_revision"] == 4
        assert query(db, "SELECT revision FROM edits") == [(4,)]
    scenario(case, provider)


def test_claim_mutex_is_local_to_queue(scenario):
    from backend.tests.test_runs import start as start_demo

    async def case(a, b, db):
        await start_demo(a)
        key = "31002, 'runs'::regclass::oid::int"
        with db.begin() as other:
            other.execute(text("SET LOCAL search_path TO public"))
            other.execute(text("SELECT pg_advisory_xact_lock(31002)"))
            other.execute(text(f"SELECT pg_advisory_xact_lock({key})"))
            # The old single-key mutex was busy even in an independent schema.
            assert query(db, "SELECT pg_try_advisory_xact_lock(31002)") == [(False,)]
            with db.begin() as same:
                same.execute(text(f"SELECT pg_advisory_xact_lock({key})"))
                assert worker.claim(db) is None
            assert worker.process_one(db)
    scenario(case)


def test_expired_sent_call_blocks_next_dispatch_before_maintenance(scenario):
    provider, requests = setup()

    async def case(a, b, db):
        await start(a)
        await start(b)
        first, second = worker.claim(db, provider), worker.claim(db, provider)
        assert budget.reserve(db, first, provider) and budget.reserve(db, second, provider)
        assert budget.dispatch(db, first, provider)
        with db.begin() as conn:
            conn.execute(text("UPDATE reviews SET lease_until=now() WHERE claim_id=:claim"), {"claim": first.claim_id})
        assert not budget.dispatch(db, second, provider)
        worker.recover(db, provider)
        assert not requests and counters(db) == [(1, 0, 0, 1)]
        assert reconcile.status(db)["review_required"]
    scenario(case, provider)


def test_close_rollback_keeps_one_reservation(scenario, monkeypatch):
    provider, requests = setup(response())

    def unavailable(*args):
        raise RuntimeError("interrupted")

    async def case(a, b, db):
        path = await start(a)
        batch = worker.claim(db, provider)
        assert budget.reserve(db, batch, provider) and budget.dispatch(db, batch, provider)
        answer = provider.generate(batch, provider.payload(batch))
        with monkeypatch.context() as m:
            m.setattr(budget, "store_results", unavailable)
            with pytest.raises(RuntimeError, match="interrupted"):
                budget.finish(db, batch, answer)
        assert (await a.get(path)).json()["revision"] == 2 and counters(db) == [(0, 1, 0, 0)]
        assert budget.finish(db, batch, answer) and not budget.finish(db, batch, answer)
        assert (await a.get(path)).json()["revision"] == 3 and counters(db) == [(1, 0, 1029, 0)]
        assert len(requests) == 1
    scenario(case, provider)
