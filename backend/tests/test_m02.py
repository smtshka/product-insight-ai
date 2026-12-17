"""M02 operator acceptance. Never create a real HTTP transport."""

import json
import os
from datetime import timedelta

import httpx
import pytest

from backend import m02
from backend.app import budget, worker
from backend.app.main import create_app, delete_expired
from backend.tests.test_live import ZERO, counters, execute, item, query, race, response, sandbox_key, setup
from backend.tests.test_sessions import RUNS, SESSION, proof, scenario, send

pytestmark = [pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL"),
              pytest.mark.usefixtures("sandbox_key")]


def answers():
    return [item(n, problems=[dict(category="confirmation", subcategory="missing_code", entity="sms",
                                   quote=quote)], reason=None)
            for n, quote in [(2, "СМС с кодом нет"), (3, "Жду код перевода по СМС")]] + [item(4)]


def check_request(requests):
    assert len(requests) == 1
    payload, = requests
    assert payload["model"] == "openai/gpt-6-luna"
    assert payload["max_tokens"] == 3600 and payload["tool_choice"] == "none"
    assert payload["response_format"]["json_schema"]["strict"]
    assert json.loads(payload["messages"][1]["content"]) == [
        dict(row_id=r["source_row"], text=r["original_text"]) for r in m02.read_input()[1]["rows"]]


def test_m02_denials(scenario, monkeypatch, tmp_path):
    provider, requests = setup()
    async def case(a, b, db):
        with pytest.raises(m02.Refused, match="approval_required"):
            m02.run_once(db, transport=provider.transport)
        assert m02.main([]) == m02.main(["--approve"]) == 1
        with pytest.raises(RuntimeError, match="configuration_unavailable"):
            create_app(db, provider=m02._Operator(provider.transport))
        with monkeypatch.context() as env:
            env.setenv("APP_MODE", "live")
            with pytest.raises(RuntimeError, match="configuration_unavailable"):
                create_app(db)
        assert (await a.get(SESSION)).json()["mode"] == "demo"
        data = m02.FILE.read_bytes()
        preview = await send(a, data=data)
        fields = proof(preview.json()) | {"expected_mode": "live"}
        denied = await send(a, path=RUNS, fields=fields, data=data)
        assert denied.status_code == 409 and denied.json()["mode"] == "demo"
        with monkeypatch.context() as env:
            env.delenv("MOZG_API_KEY")
            with pytest.raises(m02.Refused, match="configuration_unavailable"):
                m02.run_once(db, approved=True, transport=provider.transport)
        altered = tmp_path / "m02.csv"
        altered.write_bytes(data + b" ")
        monkeypatch.setattr(m02, "FILE", altered)
        with pytest.raises(m02.Refused, match="dataset_not_allowed"):
            m02.run_once(db, approved=True, transport=provider.transport)
        assert not requests and not m02.status(db)["consumed"]
        assert not query(db, "SELECT id FROM runs")
    scenario(case)


def test_m02_cli_once(scenario, monkeypatch, capsys):
    provider, requests = setup(response(answers()))
    async def case(a, b, db):
        monkeypatch.setattr(m02, "make_engine", lambda: db)
        monkeypatch.setattr(m02, "operator_transport", lambda: provider.transport)
        monkeypatch.setattr(m02, "read_key", lambda: "synthetic-only")
        assert m02.main([m02.APPROVAL]) == 0
        assert "MOZG_API_KEY" not in os.environ
        output = capsys.readouterr().out
        assert "synthetic-only" not in output
        report = json.loads(output)
        check_request(requests)
        assert report["mode"] == "live" and report["status"] == "completed" and report["consumed"]
        assert report["split"] == "smoke" and report["total_tokens"] == 1029
        assert [row["keys"] for row in report["rows"]] == [["confirmation/missing_code/sms"]]*2 + [[]]
        assert report["rows"][2]["reason"] == "no_complaint"
        assert counters(db) == [(1, 0, 1029, 0)]
        assert query(db, "SELECT call_limit,used_calls,reserved_calls FROM runs") == [(1, 1, 0)]
        assert (await a.get(SESSION)).json()["mode"] == "demo"
        assert (await a.get(RUNS)).json()["items"] == []
        assert (await a.get(f"{RUNS}/{report['run_id']}")).status_code == 404
        assert m02.main(["--status"]) == 0
        assert m02.main([m02.APPROVAL]) == 1
        assert "m02_already_used" in capsys.readouterr().err
        assert len(requests) == 1
    scenario(case)


def test_m02_concurrent_and_retained(scenario, monkeypatch):
    pairs = [setup(response(answers())) for _ in range(2)]
    async def case(a, b, db):
        def attempt(pair):
            try:
                return m02.run_once(db, approved=True, transport=pair[0].transport)["status"]
            except m02.Refused as exc:
                return str(exc)
        assert sorted(race(attempt, pairs)) == ["completed", "m02_already_used"]
        assert sorted(len(req) for _, req in pairs) == [0, 1]
        assert query(db, "SELECT count(*) FROM calls") == [(1,)]
        assert query(db, "SELECT count(*) FROM runs") == [(1,)]
        assert counters(db) == [(1, 0, 1029, 0)]
        day = query(db, "SELECT day_utc FROM daily_usage")[0][0]
        monkeypatch.setattr(budget, "reservation_day", lambda conn: day + timedelta(days=1))
        db.dispose()
        worker.recover(db)
        assert attempt(setup()) == "m02_already_used"
        execute(db, "UPDATE sessions SET expires_at=clock_timestamp()")
        delete_expired(db)
        assert query(db, "SELECT count(*) FROM runs") == [(0,)]
        assert m02.status(db)["consumed"]
        assert attempt(setup()) == "m02_already_used"
    scenario(case)


@pytest.mark.parametrize("failure,unknown", [
    (httpx.ReadTimeout("synthetic"), True),
    (response(answers(), usage=None), True),
    (httpx.Response(429, json={"usage": ZERO}), False),
    (httpx.Response(402, json={"usage": ZERO}), False),
    (httpx.Response(413, json={"usage": ZERO, "error": {"code": "input_too_large"}}), False),
    (response("invalid"), False),
    (response(answers()[:2]), False),
])
def test_m02_never_requeues(scenario, failure, unknown):
    provider, requests = setup(failure)
    async def case(a, b, db):
        report = m02.run_once(db, approved=True, transport=provider.transport)
        assert report["usage_unknown"] is unknown and report["review_required"] is unknown
        assert report["used_calls"] == 1 and report["reserved_calls"] == 0
        if unknown:
            assert report["total_tokens"] is None
            assert report["stop_reason"] == "usage_unknown"
        assert report["status"] in ("failed", "partial", "completed")
        assert all(r["status"] in ("succeeded", "failed") for r in report["rows"])
        assert query(db, "SELECT DISTINCT attempts,repair_used,repair_code,batch_cap FROM reviews") == [
            (1, False, None, 5)]
        assert query(db, "SELECT kind,state,cardinality(review_ids) FROM calls") == [("classify", "closed", 3)]
        db.dispose()
        worker.recover(db)
        with pytest.raises(m02.Refused, match="m02_already_used"):
            m02.run_once(db, approved=True, transport=provider.transport)
        check_request(requests)
    scenario(case)


def test_m02_atomic_rollback_and_crash(scenario, monkeypatch):
    provider, requests = setup()
    async def case(a, b, db):
        operator = m02._Operator(provider.transport)
        with monkeypatch.context() as patch:
            patch.setattr(budget, "dispatch", lambda *args: False)
            with pytest.raises(m02.Refused, match="budget_unavailable"):
                m02.run_once(db, approved=True, transport=provider.transport)
        assert not m02.status(db)["consumed"] and counters(db) == []
        assert not query(db, "SELECT id FROM runs")
        # Process stops after committing the dispatch boundary but before recording a result.
        m02.reserve_once(db, operator)
        db.dispose()
        execute(db, "UPDATE reviews SET lease_until=clock_timestamp()")
        worker.recover(db)
        worker.recover(db)
        assert counters(db) == [(1, 0, 0, 1)]
        assert m02.status(db)["usage_unknown"]
        with pytest.raises(m02.Refused, match="m02_already_used"):
            m02.run_once(db, approved=True, transport=provider.transport)
        assert not requests
    scenario(case)


def test_m02_midnight_during_admission(scenario, monkeypatch):
    provider, requests = setup()
    async def case(a, b, db):
        with db.connect() as conn:
            day = budget.reservation_day(conn)
        days = iter([day, day + timedelta(days=1), day + timedelta(days=1)])
        monkeypatch.setattr(budget, "reservation_day", lambda conn: next(days))
        with pytest.raises(m02.Refused, match="budget_day_changed"):
            m02.run_once(db, approved=True, transport=provider.transport)
        assert not requests and not m02.status(db)["consumed"]
        assert not counters(db) and not query(db, "SELECT id FROM runs")
    scenario(case)
