import asyncio
import os
from uuid import uuid4

import anyio
import pytest
from sqlalchemy import text

from backend.app import cards, runs, worker
from backend.app.main import delete_expired
from backend.prepare import prepare
from backend.tests.test_edits import edit, fixture, original, read, span
from backend.tests.test_runs import C01, as_csv, start
from backend.tests.test_sessions import SESSION, scenario

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


def url(path, run, entity="unclear_status/transfer"):
    return path + "/cards/" + span(run, entity)["issue_id"]


async def get(a, target):
    response = await a.get(target)
    assert response.status_code == 200
    return response.json()


def body(card, **changes):
    return dict(dict(expected_revision=card["revision"], state="verified",
                     hypothesis=card["hypothesis"], question=card["question"],
                     selected_review_ids=card["selected_review_ids"]), **changes)


async def save(a, target, card, **changes):
    result = await a.put(target, json=body(card, **changes))
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["revision"] == data["summary"]["revision"] == data["card"]["revision"]
    return data["card"]


async def confirm(a, target, rows, selected=(2, 4)):
    card = await save(a, target, await get(a, target), selected_review_ids=[rows[i]["id"] for i in selected])
    assert card["state"] == "verified" and card["verified_revision"] == card["revision"]
    return card


async def download(a, target, rev, status=200):
    response = await a.get(target + "/export", params={"revision": rev})
    assert response.status_code == status
    if status == 200:
        assert response.headers["content-type"] == "text/plain; charset=utf-8"
        assert response.headers["x-processing-mode"] == "demo"
        assert response.headers["x-run-revision"] == str(rev)
        assert response.headers["content-disposition"].startswith("attachment;")
        return response.content.decode("utf-8")
    if status == 409:
        assert "current_revision" in response.text


def test_c02_c06_sources_and_selective_reset(scenario):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        first, second = url(path, run), url(path, run, "receipt")
        card = await confirm(a, first, rows)
        report = await download(a, first, card["revision"])
        assert "Демо-режим" in report and "first_only" in report and "3 из 4" in report
        assert "Наблюдение\n" + card["observation"] in report
        assert "Исследовательская гипотеза\n" + card["hypothesis"] in report
        assert "Вопрос для исследования\n" + card["question"] in report
        quotes = report.split("Выбранные цитаты\n")[1].split("\n\n")[0]
        assert [line.split()[1] for line in quotes.splitlines()] == ["2", "4"]
        assert report.split("Все отзывы группы\n")[1] == "\n".join(
            f"Строка {i} · demo\n{rows[i]['original_text']}\n" for i in (2, 3, 4))
        other = await confirm(a, second, rows)
        links = [p for p in original(rows[2]) if p["issue_id"] == other["issue_id"]]
        result = await edit(a, path, rows[2], other["revision"], links)
        assert [x["issue_id"] for x in result["affected_cards"]] == [card["issue_id"]]
        reset = await get(a, first)
        assert reset["state"] == "draft" and reset["verified_revision"] is reset["verified_at"] is None
        assert reset["selected_review_ids"] == [rows[4]["id"]]
        assert [i["source_row"] for i in reset["evidence"]] == [3, 4]
        assert "2 из 4" in reset["observation"]
        kept = await get(a, second)
        for key in ("state", "selected_review_ids", "verified_revision", "verified_at", "evidence"):
            assert kept[key] == other[key]
        await download(a, second, kept["revision"])
        again = await confirm(a, first, rows, (3, 4))
        report = await download(a, first, again["revision"])
        assert "Строка 2 " not in report and "Строка 3 " in report and "Строка 4 " in report
        await edit(a, path, rows[3], again["revision"], [], "ambiguous")
        one = await get(a, first)
        assert len(one["evidence"]) == 1 and (await a.put(first, json=body(one))).status_code == 422
        log = (await get(a, path+"/edits"))["items"]
        assert len(log) == 5 and log[2]["before_json"]["affected_cards"][0]["state"] == "verified"
        assert log[2]["after_json"]["affected_cards"][0]["removed_review_id"] == rows[2]["id"]
    scenario(case)


def test_card_validation_history_and_revision(scenario):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        card = await get(a, target)
        await download(a, target, run["revision"], 409)
        chosen = [rows[i]["id"] for i in (2, 4)]
        for changes in (dict(selected_review_ids=[]), dict(selected_review_ids=chosen[:1]*2),
                        dict(selected_review_ids=chosen+[rows[5]["id"]]), dict(hypothesis=" "),
                        dict(question="\t"), dict(question="a"*501), dict(observation="fake")):
            payload = body(card, selected_review_ids=chosen)
            assert (await a.put(target, json=payload | changes)).status_code == 422
        verified = await confirm(a, target, rows)
        assert verified["revision"] == card["revision"] + 1
        assert await save(a, target, verified, selected_review_ids=chosen[::-1]) == verified
        assert (await a.put(target, json=body(card))).status_code == 409
        for changes in (dict(hypothesis="Возможно, статус трудно заметить."),
                        dict(question="Как вы проверяете статус?"), dict(selected_review_ids=chosen+[rows[3]["id"]])):
            draft = await save(a, target, verified, **changes)
            assert draft["state"] == "draft" and draft["verified_at"] is None
            await download(a, target, verified["revision"], 409)
            await download(a, target, draft["revision"], 409)
            verified = await save(a, target, draft)
            assert verified["state"] == "verified"
        log = (await get(a, path+"/edits"))["items"]
        assert len(log) == 7 and all(e["target_type"] == "card" for e in log)
        assert log[0]["after_json"]["selected_rows"] == [2, 4]
        assert log[-1]["after_json"]["selected_rows"] == [2, 3, 4]
    scenario(case)


def test_fragment_reset_and_rollback(scenario, monkeypatch):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        verified = await confirm(a, target, rows)
        links = [span(run, "unclear_status/transfer", 0, len(rows[3]["original_text"]))]
        def fail(*args):
            raise RuntimeError("audit_failed")
        with monkeypatch.context() as m:
            m.setattr("backend.app.edits.audit_state", fail)
            with pytest.raises(RuntimeError, match="audit_failed"):
                await edit(a, path, rows[3], verified["revision"], links)
        assert await get(a, target) == verified
        await edit(a, path, rows[3], verified["revision"], links)
        reset = await get(a, target)
        assert reset["state"] == "draft" and reset["selected_review_ids"] == verified["selected_review_ids"]
        again = await save(a, target, reset)
        links = [span(run, "unclear_status/transfer", 0, 5)]
        await edit(a, path, rows[2], again["revision"], links)
        draft = await get(a, target)
        assert draft["selected_review_ids"] == [rows[4]["id"]]
        assert draft["evidence"][0]["quote"] == rows[2]["original_text"][:5]
    scenario(case)


def test_h06_snapshot(scenario, monkeypatch):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        verified = await confirm(a, target, rows)
        rev = verified["revision"]
        evidence = cards.evidence

        def interleave(conn, params):
            assert conn.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            assert conn.scalar(text("SHOW transaction_read_only")) == "on"
            result = anyio.from_thread.run(edit, a, path, rows[2], rev, [span(run, "receipt")])
            assert result["revision"] == rev + 1
            return evidence(conn, params)

        with monkeypatch.context() as m:
            m.setattr(cards, "evidence", interleave)
            report = await download(a, target, rev)
        assert "3 из 4" in report and rows[2]["original_text"] in report and report.count("Строка 2 ") == 2
        await download(a, target, rev, 409)
        draft = await get(a, target)
        assert "2 из 4" in draft["observation"] and draft["state"] == "draft"
        assert draft["selected_review_ids"] == [rows[4]["id"]]
    scenario(case)


def test_h02_old_snapshot(scenario, monkeypatch):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        old = await get(a, target)
        # Simulate another active catalogue without shipping a second production taxonomy.
        newer = runs.Taxonomy.model_validate(runs.read_taxonomy().model_dump() | {"version": "transfers.v2"})
        for _, _, _, entity in newer.entries():
            entity.title = "Новое название"
            entity.hypothesis = "Новая гипотеза"
        prepare(db, newer)
        monkeypatch.setattr(runs, "read_taxonomy", lambda: newer)
        monkeypatch.setattr(worker, "read_taxonomy", lambda: newer)
        monkeypatch.setattr(worker, "VERSION", newer.version)
        other = await fixture(b, db)
        current = await get(b, other)
        assert current["taxonomy_version"] == "transfers.v2"
        assert (await get(b, url(other, current)))["hypothesis"] == "Новая гипотеза"
        assert await get(a, target) == old
        assert (await get(a, path))["groups"] == run["groups"]
        verified = await confirm(a, target, rows)
        report = await download(a, target, verified["revision"])
        for value in (old["title"], old["hypothesis"], old["key"], "transfers.v1"):
            assert value in report
        assert "Новая гипотеза" not in report
    scenario(case)


def test_h03_card_owner_and_expiry(scenario):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        card = await confirm(a, target, rows)
        await b.get(SESSION)
        assert (await a.get(path+"/cards/"+str(uuid4()))).status_code == 404
        for headers in ({"Origin": "https://other.example"}, {"X-Product-Insight": ""}):
            assert (await a.put(target, headers=headers, json=body(card))).status_code == 403
        for client, status in ((b, 404), (a, 401)):
            if client is a:
                with db.begin() as conn:
                    conn.execute(text("UPDATE sessions SET expires_at=now()"))
            assert (await client.get(target)).status_code == status
            assert (await client.put(target, json=body(card))).status_code == status
            await download(client, target, card["revision"], status)
        delete_expired(db)
        with db.connect() as conn:
            for table in ("cards", "card_quotes", "edits"):
                assert not conn.scalar(text(f"SELECT count(*) FROM {table}"))
    scenario(case)


def test_concurrent_confirmation_and_audit_rollback(scenario, monkeypatch):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        card = await get(a, target)
        data = body(card, selected_review_ids=[rows[i]["id"] for i in (2, 4)])

        def fail(*args):
            raise RuntimeError("audit_failed")

        with monkeypatch.context() as m:
            m.setattr(cards, "audit", fail)
            with pytest.raises(RuntimeError, match="audit_failed"):
                await a.put(target, json=data)
        assert await get(a, target) == card
        assert (await get(a, path+"/edits"))["items"] == []
        results = await asyncio.gather(a.put(target, json=data), a.put(target, json=data))
        assert sorted(r.status_code for r in results) == [200, 409]
        assert (await get(a, target))["verified_revision"] == run["revision"] + 1
        assert len((await get(a, path+"/edits"))["items"]) == 1
    scenario(case)


def test_c03_c04_partial_export(scenario):
    async def case(a, b, db):
        path = await fixture(a, db)
        run, rows = await read(a, path)
        target = url(path, run)
        with db.begin() as conn:
            conn.execute(text("DELETE FROM review_issues WHERE review_id=:id"), {"id": rows[4]["id"]})
            conn.execute(text("UPDATE reviews SET status='budget_exceeded',error_type='run_budget',"
                              "validated_output=NULL WHERE source_row=4"))
            conn.execute(text("UPDATE runs SET status='partial',stop_reason='run_budget'"))
        first = await confirm(a, target, rows, (2, 3))
        report = await download(a, target, first["revision"])
        assert "неполная" in report and "Общее покрытие — 3/4" in report
        await edit(a, path, rows[4], first["revision"], original(rows[4]))
        draft = await get(a, target)
        assert draft["state"] == "draft" and "3 из 4" in draft["observation"]
        again = await save(a, target, draft)
        report = await download(a, target, again["revision"])
        for value in ("Машинное покрытие — 3/4", "Общее покрытие — 4/4", "Вручную — 1. Без решения — 0",
                      "неполная", "Строка 4 · manual", "partial", "run_budget"):
            assert value in report
    scenario(case)


def test_c05_failed_export(scenario):
    async def case(a, b, db):
        path = await start(a, as_csv(C01))
        with db.begin() as conn:
            conn.execute(text("UPDATE runs SET rules_version='missing'"))
        assert not worker.claim(db)
        run, rows = await read(a, path)
        rev = run["revision"]
        for i in (2, 3):
            pos = rows[i]["original_text"].index("статус")
            links = [span(run, "unclear_status/transfer", pos, pos+6)]
            rev = (await edit(a, path, rows[i], rev, links))["revision"]
        await edit(a, path, rows[5], rev, [], "no_complaint")
        target = url(path, run)
        card = await confirm(a, target, rows, (2, 3))
        report = await download(a, target, card["revision"])
        for value in ("2 из 4", "failed", "configuration_unavailable", "неполная", "Строка 2 · manual",
                      "Строка 3 · manual", "Машинное покрытие — 0/4", "Общее покрытие — 3/4"):
            assert value in report
    scenario(case)
