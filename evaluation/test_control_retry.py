"""PostgreSQL rehearsal for the one-off 7B admission. Only MockTransport."""
import json
import os
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from backend import m02, reconcile
from backend.app import budget
from backend.app.classification import CallLimits
from backend.app.mozg import _ChatCompletions
from backend.tests.test_live import query, race, response
from backend.tests.test_sessions import scenario
from . import control, control_retry as retry
from .corpus import digest, read_json

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


@pytest.fixture(scope="module")
def prepared():
    lock = control.approved_lock()
    current, dataset, data, result, proof, batches = control.plan()
    assert current["sha256"] == lock["sha256"]
    return lock, (current, replace(dataset, version="control.mock.v1"), data, result, proof, batches)


@pytest.fixture
def rehearsal(prepared, monkeypatch, tmp_path):
    lock, plan = prepared
    monkeypatch.setenv("LLM_CALLS_PER_RUN", "120")
    monkeypatch.setenv("LLM_CALLS_PER_DAY", "480")
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.delenv("MOZG_API_KEY", raising=False)
    monkeypatch.setattr(control, "approved_lock", lambda: lock)
    monkeypatch.setattr(control, "plan", lambda: plan)
    monkeypatch.setattr(retry, "ARCHIVE", tmp_path / "run.json")
    key_reads = []
    requests = []

    def setup(db, event):
        def handler(request):
            body = json.loads(request.content)
            rows = json.loads(body["messages"][1]["content"])
            requests.append(rows)
            if len(requests) == 1:
                return httpx.Response(401, json={})
            if event == "lost" and len(requests) == 3:
                raise httpx.ReadTimeout("mock")
            if event == "cap" and (len(requests) == 2 or len(requests) > 17):
                return response("invalid")
            return response([dict(row_id=r["row_id"], problems=[], reason="no_complaint") for r in rows])

        monkeypatch.setattr(control, "make_engine", lambda: db)
        monkeypatch.setattr(retry, "make_engine", lambda: db)
        monkeypatch.setattr(m02, "read_key", lambda: key_reads.append(1) or "synthetic-only")
        monkeypatch.setattr(m02, "operator_transport", lambda: httpx.MockTransport(handler))
        assert control.main([control.APPROVE, "--out", str(retry.ARCHIVE)]) == 2
        old = read_json(retry.ARCHIVE)
        assert old["meta"]["status"] == "failed" and len(requests) == 1
        assert old["calls"][0]["error_type"] == "configuration_unavailable"
        with db.connect() as conn:
            monkeypatch.setattr(retry, "DAY", budget.reservation_day(conn))
        monkeypatch.setattr(retry, "ORIGINAL", UUID(old["meta"]["run_id"]))
        monkeypatch.setattr(retry, "CLAIM", UUID(old["calls"][0]["claim_id"]))
        monkeypatch.setattr(retry, "ARCHIVE_HASH", digest(retry.ARCHIVE.read_bytes()))
        key_reads.clear()
        return requests, key_reads

    return setup


def resolve(db, charge=0):
    assert reconcile.resolve(db, retry.CLAIM, Decimal(charge), None, checked=True) == "resolved"


def release(db):
    assert reconcile.release(db, Decimal(25), approved=True) == "released"


@pytest.mark.parametrize("event,total,ok", [("normal", 17, 80), ("cap", 20, 75), ("lost", 3, 5)])
def test_retry_limit_and_original_history(scenario, rehearsal, tmp_path, event, total, ok):
    async def case(a, b, db):
        requests, keys = rehearsal(db, event)
        out = tmp_path / "retry.json"
        args = [retry.APPROVE, "--out", str(out)]
        assert retry.main(args) == 1
        resolve(db)
        assert retry.main(args) == 1  # unresolved=0 still requires an operator release
        release(db)
        assert retry.main(["--status"]) == 0
        assert retry.main([retry.APPROVE, "--out", str(retry.ARCHIVE)]) == 1
        assert not keys and len(requests) == 1
        old = query(db, "SELECT * FROM runs")[0], query(db, "SELECT * FROM calls")[0]
        audit = reconcile.status(db)["reconciliation"][str(retry.CLAIM)]
        assert retry.main(args) == (0 if event == "normal" else 2)
        assert "MOZG_API_KEY" not in os.environ
        snapshot = read_json(out)
        assert snapshot["meta"]["transport"] == "mock"
        assert snapshot["meta"]["combined_calls"] == total
        assert snapshot["meta"]["call_limit"] == 19
        assert snapshot["meta"]["original_run_id"] == str(retry.ORIGINAL)
        assert snapshot["usage"]["used_calls"] == total - 1
        assert len(snapshot["records"]) == 80
        assert sum(r["status"] == "succeeded" for r in snapshot["records"].values()) == ok
        assert [len(r) for r in requests[1:]] == [5]*min(total-1, 16) + [1]*max(total-17, 0)
        assert all(set(r) == {"row_id", "text"} for group in requests for r in group)
        state = retry.status(db)
        assert state["control_run_id"] == retry.ORIGINAL != state["control_retry_run_id"]
        assert state["day_used"] == total and not state["day_reserved"]
        assert state["unresolved"] == int(event == "lost")
        assert old[0] in query(db, "SELECT * FROM runs") and old[1] in query(db, "SELECT * FROM calls")
        assert audit == reconcile.status(db)["reconciliation"][str(retry.CLAIM)]
        assert digest(retry.ARCHIVE.read_bytes()) == retry.ARCHIVE_HASH
        db.dispose()
        assert retry.main([retry.APPROVE, "--out", str(tmp_path / "again.json")]) == 1
        assert control.main([control.APPROVE, "--out", str(tmp_path / "old.json")]) == 1
        copy = tmp_path / "saved.json"
        assert retry.main(["--recover", "--out", str(copy)]) == (0 if ok == 80 else 2)
        assert read_json(copy) == snapshot
        assert len(keys) == 1 and len(requests) == total
    scenario(case)


@pytest.mark.parametrize("event", ["charge", "date", "claim", "snapshot", "day_usage"])
def test_retry_refusals_before_key(scenario, rehearsal, tmp_path, monkeypatch, event):
    async def case(a, b, db):
        requests, keys = rehearsal(db, event)
        resolve(db, int(event == "charge"))
        release(db)
        if event == "date":
            monkeypatch.setattr(retry, "DAY", retry.DAY - timedelta(days=1))
        if event == "claim":
            monkeypatch.setattr(retry, "CLAIM", uuid4())
        if event == "snapshot":
            monkeypatch.setattr(retry, "ARCHIVE_HASH", "0"*64)
        if event == "day_usage":
            with db.begin() as conn:
                conn.execute(text("UPDATE daily_usage SET used_calls=2"))
        assert retry.main([retry.APPROVE, "--out", str(tmp_path / "retry.json")]) == 1
        assert not keys and len(requests) == 1 and retry.status(db)["control_retry_run_id"] is None
    scenario(case)


def test_retry_concurrent_admission(scenario, rehearsal, prepared, monkeypatch):
    async def case(a, b, db):
        requests, _ = rehearsal(db, "normal")
        resolve(db)
        release(db)
        monkeypatch.setenv("MOZG_API_KEY", "synthetic-only")
        _, dataset, data, result, proof, batches = prepared[1]
        provider = _ChatCompletions(transport=m02.operator_transport(), datasets=(dataset,), parallelism=1,
                                    limits=CallLimits(per_run=19, per_day=20))

        def attempt(_):
            try:
                return retry.admit(db, provider, data, result, proof)
            except m02.Refused as exc:
                return str(exc)

        outcomes = race(attempt, [1, 2])
        run_id = retry.status(db)["control_retry_run_id"]
        assert run_id and set(outcomes) == {run_id, "control_retry_already_used"}
        retry.generate(db, provider, run_id, batches)
        assert len(requests) == 17 and retry.status(db)["day_used"] == 17
    scenario(case)
