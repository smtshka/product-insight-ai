"""Offline rehearsal: constant synthetic answers, no calls to a model."""
import json
import os
from collections import Counter

import httpx
import pytest
from sqlalchemy import text

from backend.tests.test_live import ZERO, response
from backend.tests.test_sessions import scenario
from . import control
from .corpus import freeze, load_split, read_json, write_json
from .experiment import score

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


@pytest.fixture
def prepared(monkeypatch, tmp_path):
    monkeypatch.delenv("MOZG_API_KEY", raising=False)
    monkeypatch.setenv("LLM_CALLS_PER_RUN", "120")
    monkeypatch.setenv("LLM_CALLS_PER_DAY", "480")
    prepared = control.plan()
    # Test-only lock, outside the operator's paths. Never replace the approved lock.
    decisions = read_json(control.LOCK)["approved"]["decisions"]
    lock = freeze(dict(sha256=prepared[0]["sha256"], decisions=decisions), True)
    monkeypatch.setattr(control, "CONTROL_LOCK", tmp_path / "fixture.lock.json")
    write_json(control.CONTROL_LOCK, lock)
    monkeypatch.setattr(control, "plan", lambda: prepared)
    monkeypatch.setattr(control.m02, "read_key", lambda: "synthetic-only")
    return (lock, *prepared[1:])


@pytest.mark.parametrize("event,expected_calls,processed", [
    ("normal", 16, 80), ("repair", 17, 80), ("cap", 20, 75),
    ("lost", 2, 5), ("payment", 2, 5), ("rate", 2, 5), ("lower", 2, 10),
    ("expired", 2, 5),
])
def test_control_rehearsal(scenario, prepared, event, expected_calls, processed,
                           monkeypatch, tmp_path):
    lock, _, _, _, _, batches = prepared
    assert len(batches) == 16 and {len(b) for b in batches} == {5}
    requests = []
    out = tmp_path / "predictions.json"

    def handler(request):
        body = json.loads(request.content)
        data = json.loads(body["messages"][1]["content"])
        requests.append((body, data))
        i = len(requests)
        if i == 2:
            if event == "expired":
                with control.make_engine().begin() as conn:
                    conn.execute(text("UPDATE reviews SET lease_until=now() WHERE status='processing'"))
            if event == "lost":
                raise httpx.ReadTimeout("synthetic")
            if event in ("payment", "rate"):
                return httpx.Response(402 if event == "payment" else 429, json={"usage": ZERO})
        # Deliberately independent of gold labels and input wording.
        rows = [dict(row_id=r["row_id"], problems=[], reason="no_complaint") for r in data]
        if event == "repair" and i == 1:
            rows.pop()
        if event == "cap" and (i == 1 or i > 16):
            return response("invalid")
        return response(rows)

    class TrackedTransport(httpx.MockTransport):
        closes = 0

        def close(self):
            self.closes += 1

    async def case(a, b, db):
        transport = TrackedTransport(handler)
        monkeypatch.setattr(control, "make_engine", lambda: db)
        monkeypatch.setattr(control.m02, "operator_transport", lambda: transport)
        if event == "lower":
            monkeypatch.setenv("LLM_CALLS_PER_RUN", "2")
        assert control.main(["--status"]) == 0 and not requests
        assert control.main([control.APPROVE, "--out", str(out)]) == (0 if processed == 80 else 2)
        assert transport.closes == 1
        assert "MOZG_API_KEY" not in os.environ
        snapshot = read_json(out)
        assert "metrics" not in snapshot and len(snapshot["records"]) == 80
        assert snapshot["meta"]["transport"] == "mock" and snapshot["meta"]["policy"] == "first_only"
        assert len(requests) == expected_calls == len(snapshot["calls"]) == snapshot["usage"]["used_calls"]
        assert Counter(r["status"] for r in snapshot["records"].values())["succeeded"] == processed
        for i, (body, data) in enumerate(requests):
            assert body["model"] == "openai/gpt-6-luna" and body["max_tokens"] == len(data)*1200
            assert len(body["messages"]) == 2 and body["messages"][0]["role"] == "system"
            assert "C018" not in body["messages"][0]["content"]
            assert all(set(r) == {"row_id", "text"} for r in data)
            assert all(r["text"] not in body["messages"][0]["content"] for r in data)
            if i < 16:
                assert data == [dict(row_id=n, text=t) for n, t in batches[i]]
                assert snapshot["calls"][i]["kind"] == "classify"
            else:
                assert len(data) == 1 and (data[0]["row_id"], data[0]["text"]) in batches[0]
                assert snapshot["calls"][i]["kind"] == "repair"
        if event == "lost":
            assert snapshot["usage"]["total_tokens"] is None
            assert snapshot["meta"]["stop_reason"] == "usage_unknown"
            assert control.status(db)["review_required"]
        if event == "expired":
            assert snapshot["usage"]["total_tokens"] == 2*1029
            assert snapshot["meta"]["stop_reason"] == "lease_expired"
        if event in ("lower", "cap"):
            assert snapshot["meta"]["stop_reason"] == "run_budget"
        if event == "normal" or event == "lost":
            # Validate denominators on a persisted mock snapshot. Never publish these scores.
            report, _ = score(snapshot, "control", load_split("control"), lock)
            assert report["all_rows"]["exact"]["d"] == 80
            assert report["successful_only"]["exact"]["d"] == processed
            assert report["coverage"]["unprocessed"]["n"] == 80-processed
            assert report["usage"]["processing_seconds"] >= 0
            for scope in ("categories", "keys"):
                assert {"micro", "macro", "groups"} == set(report["all_rows"][scope])
        assert control.main([control.APPROVE, "--out", str(tmp_path / "repeat.json")]) == 1
        assert len(requests) == expected_calls
        assert control.main(["--recover", "--out", str(tmp_path / "saved.json")]) in (0, 2)
        assert read_json(tmp_path / "saved.json") == snapshot
    scenario(case)


def test_missing_lock_refused_before_key(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(control, "CONTROL_LOCK", tmp_path / "absent")
    monkeypatch.setattr(control.m02, "read_key", lambda: pytest.fail("unexpected key prompt"))
    assert control.main([control.APPROVE, "--out", str(tmp_path / "x")]) == 1
    assert "control_lock_required" in capsys.readouterr().err


def test_control_blocked_without_approval_or_free_day(scenario, prepared, monkeypatch, tmp_path):
    requests = []
    async def case(a, b, db):
        monkeypatch.setattr(control, "make_engine", lambda: db)
        monkeypatch.setattr(control.m02, "operator_transport", lambda: httpx.MockTransport(requests.append))
        assert control.main(["--plan"]) == 0 and not requests
        with pytest.raises(SystemExit):
            control.main(["--approve", "--out", str(tmp_path / "x")])
        with db.begin() as conn:
            conn.execute(text("INSERT INTO daily_usage(day_utc,used_calls) VALUES (:day,1)"),
                         {"day": control.budget.reservation_day(conn)})
        assert control.main([control.APPROVE, "--out", str(tmp_path / "x")]) == 1
        assert not requests and not control.status(db)["control_run_id"]
    scenario(case)
