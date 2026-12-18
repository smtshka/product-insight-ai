"""8A: cross-boundary checks against a dedicated PostgreSQL schema."""
import os

import httpx
import pytest
from sqlalchemy import text

from backend.app import worker
from backend.app.sessions import COOKIE, token_hash
from backend.tests.test_cards import confirm, download, url
from backend.tests.test_edits import edit, groups, read, span
from backend.tests.test_imports import excel
from backend.tests.test_runs import as_csv, start
from backend.tests.test_sessions import RUNS, SESSION, scenario, send

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


@pytest.fixture
def offline_demo(monkeypatch):
    attempted = []

    def refuse(*args, **kwargs):
        attempted.append(True)
        pytest.fail("A demo request reached the network transport")

    # ASGITransport and MockTransport remain usable. A stray SDK client must fail before I/O.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setenv("MOZG_API_KEY", "synthetic-only")
    yield
    assert not attempted


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_rejected_then_corrected_upload(scenario, offline_demo, fmt):
    async def case(a, b, db):
        await a.get(SESSION)
        name = "reviews." + fmt
        if fmt == "csv":
            bad = as_csv([["text", " text "], ["a", "b"]])
            code = "duplicate_header"
        else:
            bad = excel([["text"], ["=1+1"]])
            code = "formula"
        rejected = await send(a, data=bad, name=name)
        assert rejected.status_code == 422 and rejected.json()["error"]["code"] == code
        assert (await a.get(RUNS)).json()["items"] == []
        rows = [["text"], ['🙂 "Чек"\nне скачивается.'], ['🙂 "ЧЕК"   НЕ СКАЧИВАЕТСЯ.'],
                ['🙂 "Чек" не скачивается!'], [" "]]
        data = b"\xef\xbb\xbf" + as_csv(rows) if fmt == "csv" else excel(rows, extra=True)
        path = await start(a, data, name)
        assert worker.process_one(db)
        run, records = await read(a, path)
        assert run["mode"] == "demo" and run["eligible_count"] == 2
        assert run["excluded_counts"] == {"invalid": 1, "excluded_duplicate": 1}
        assert records[2]["original_text"] == rows[1][0]
        assert records[3]["duplicate_of"] == records[2]["id"]
        assert records[4]["duplicate_of"] is None
        with db.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM calls")) == 0
            assert conn.scalar(text("SELECT count(*) FROM daily_usage")) == 0
    scenario(case)


def test_partial_fix_export_and_owner_expiry(scenario, offline_demo, monkeypatch):
    async def case(a, b, db):
        rows = [["text"], ["Перевод отправил, статус неясен."], ["Платёж готов."],
                ["Спасибо."], ["Всё удобно."], ["Быстро."], ["Неясно, где итог перевода."]]
        path = await start(a, as_csv(rows))
        await b.get(SESSION)
        assert worker.process_one(db)

        def unavailable(batch):
            assert [r.source_row for r in batch.rows] == [7]
            raise OSError("synthetic failure")

        with monkeypatch.context() as patch:
            patch.setattr(worker, "evaluate", unavailable)
            assert worker.process_one(db)
        before, records = await read(a, path)
        assert before["status"] == "partial" and before["coverage"]["remaining_count"] == 1
        assert groups(before) == {"unclear_status": (1, 16.7)}
        row = records[7]
        assert row["status"] == "failed"
        fragment = span(before, "unclear_status/transfer", 0, len(row["original_text"]))
        await edit(b, path, row, before["revision"], [fragment], status=404)
        change = await edit(a, path, row, before["revision"], [fragment])
        after = change["summary"]
        assert groups(after) == {"unclear_status": (2, 33.3)}
        assert after["status"] == "partial" and after["eligible_count"] == 6
        assert after["coverage"]["machine_count"] == 5 and after["coverage"]["manual_count"] == 1
        assert after["coverage"]["total_count"] == 6 and after["coverage"]["remaining_count"] == 0
        target = url(path, after)
        card = await confirm(a, target, records, (2, 7))
        report = await download(a, target, card["revision"])
        assert "неполная" in report and "Строка 7 · manual" in report and "5/6" in report
        assert (await b.get(RUNS)).json()["items"] == []
        await download(b, target, card["revision"], status=404)
        with db.begin() as conn:
            assert conn.scalar(text("SELECT count(*) FROM calls")) == 0
            conn.execute(text("UPDATE sessions SET expires_at=now() WHERE token_hash=:hash"),
                         {"hash": token_hash(a.cookies[COOKIE])})
        await download(a, target, card["revision"], status=401)
        assert (await a.get(path + "/edits")).status_code == 401
        assert (await b.get(RUNS)).status_code == 200
        await a.get(SESSION)
        await download(a, target, card["revision"], status=404)
    scenario(case)
