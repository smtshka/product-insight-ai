import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from backend.app import worker
from backend.app.main import delete_expired
from backend.tests.test_runs import C01, as_csv, start
from backend.tests.test_sessions import RUNS, SESSION, scenario

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


async def fixture(a, db, rows=C01):
    path = await start(a, as_csv(rows))
    while worker.process_one(db):
        pass
    return path


async def read(a, path):
    run = (await a.get(path)).json()
    reviews = (await a.get(path+"/reviews")).json()
    assert run["revision"] == reviews["revision"]
    return run, {item["source_row"]:item for item in reviews["items"]}


def span(run, entity, begin=0, end=3):
    key = next(x["issue_id"] for x in run["issues"] if x["key"].endswith(entity))
    return dict(issue_id=key, start=begin, end=end)


def original(row):
    return [{k:p[k] for k in ("issue_id","start","end")} for p in row["problems"]]


def endpoint(path,row):
    return path+"/reviews/"+row["id"]


async def edit(a, path, row, revision, spans, reason=None, status=200):
    response = await a.put(endpoint(path,row),json=dict(expected_revision=revision, reason=reason,
                                                      problems=spans))
    assert response.status_code == status, response.text
    return response.json()


def immutable(db):
    with db.connect() as conn:
        return conn.execute(text("""
            SELECT original_text,status,error_type,validated_output FROM reviews ORDER BY source_row
        """)).all()


def groups(summary):
    return {i["key"].split("/")[1]:(i["count"],i["share_pct"]) for i in summary["groups"]}


def test_remove_move_and_history(scenario):
    async def case(a,b,db):
        path = await fixture(a,db)
        run,rows = await read(a,path)
        initial = immutable(db)
        by_key = {p["subcategory"]:link for p,link in zip(rows[2]["problems"],original(rows[2]))}
        left, right = by_key["unclear_status"], by_key["unavailable"]
        assert rows[2]["original_text"][left["start"]:left["end"]] == "статус неясен"
        change = await edit(a,path,rows[2],run["revision"],[right])
        assert groups(change["summary"]) == {"unclear_status":(2,50),"unavailable":(2,50)}
        assert change["review"]["problems"][0]["source"] == "demo"
        assert change["affected_issue_ids"] == [left["issue_id"]] and not change["affected_cards"]
        assert change["summary"]["revision"] == change["revision"] == run["revision"]+1
        assert change["summary"] == (await a.get(path)).json()
        history = (await a.get(path+"/edits")).json()["items"]
        assert len(history) == 1 and history[0]["before_json"]["problems"] == rows[2]["problems"]
        assert history[0]["after_json"]["problems"] == change["review"]["problems"]
        assert history[0]["actor"] == "текущая сессия" and history[0]["created_at"]
        again = await edit(a,path,rows[2],change["revision"],[right])
        assert again["revision"] == change["revision"] and not again["affected_issue_ids"]
        moved = await edit(a,path,rows[3],again["revision"],[span(run,"receipt")])
        assert groups(moved["summary"]) == {"unclear_status":(1,25),"unavailable":(3,75)}
        assert len(moved["affected_issue_ids"]) == 2
        assert moved["review"]["problems"][0]["source"] == "manual"
        entries = (await a.get(path+"/edits")).json()["items"]
        assert len(entries) == 2 and entries[0] == history[0]
        assert immutable(db) == initial
        with db.connect() as c:
            assert c.scalar(text("SELECT bool_and(actor_session_id=session_id) FROM edits JOIN runs "
                                 "ON run_id=runs.id"))
    scenario(case)


def test_partial_budget_and_union(scenario):
    async def case(a,b,db):
        path = await fixture(a,db)
        run,rows = await read(a,path)
        links = original(rows[4])
        # Synthetic terminal state only. No budget or external provider is invoked.
        with db.begin() as c:
            c.execute(text("DELETE FROM review_issues WHERE review_id=:id"),{"id":rows[4]["id"]})
            c.execute(text("UPDATE reviews SET status='budget_exceeded',error_type='run_budget',"
                           "validated_output=NULL WHERE source_row=4"))
            c.execute(text("UPDATE runs SET status='partial',stop_reason='run_budget'"))
        initial = immutable(db)
        run,rows = await read(a,path)
        assert groups(run) == {"unclear_status":(2,50),"unavailable":(1,25)}
        assert run["coverage"]["remaining_count"] == 1
        after = await edit(a,path,rows[4],run["revision"],links)
        assert {p["source"] for p in after["review"]["problems"]} == {"manual"}
        assert after["review"]["classified"] and after["review"]["status"] == "budget_exceeded"
        assert groups(after["summary"]) == {"unclear_status":(3,75),"unavailable":(2,50)}
        assert after["summary"]["coverage"]["manual_count"] == 1
        only_b = [link for link in original(rows[2]) if link["issue_id"] == span(run,"receipt")["issue_id"]]
        changed = await edit(a,path,rows[2],after["revision"],only_b)
        repeat = await edit(a,path,rows[2],changed["revision"],only_b)
        assert changed["revision"] == repeat["revision"]
        assert repeat["review"]["problems"][0]["source"] == "demo"
        assert groups(repeat["summary"]) == {"unclear_status":(2,50),"unavailable":(2,50)}
        assert repeat["summary"]["coverage"] == dict(machine_count=3,manual_count=2,total_count=4,
                                                       remaining_count=0,machine_pct=75,total_pct=100)
        history = (await a.get(RUNS)).json()["items"][0]
        assert history["coverage"] == repeat["summary"]["coverage"] and history["status"] == "partial"
        assert not (await a.get(path+"/reviews?unclassified=true")).json()["items"]
        assert len((await a.get(path+"/edits")).json()["items"]) == 2
        assert immutable(db) == initial
    scenario(case)


def test_failed_manual_and_active(scenario):
    async def case(a,b,db):
        path = await start(a,as_csv(C01))
        run,rows = await read(a,path)
        active = await edit(a,path,rows[2],0,[],"ambiguous",409)
        assert active["error"]["current_revision"] == 0
        with db.begin() as c:
            c.execute(text("UPDATE runs SET rules_version='missing'"))
        assert not worker.claim(db)
        run,rows = await read(a,path)
        initial = immutable(db)
        rev = run["revision"]
        for n in (2,3):
            start_pos = rows[n]["original_text"].index("статус")
            item = span(run,"unclear_status/transfer",start_pos,start_pos+6)
            rev = (await edit(a,path,rows[n],rev,[item]))["revision"]
        decision = await edit(a,path,rows[5],rev,[],"no_complaint")
        summary = decision["summary"]
        assert summary["status"] == "failed" and summary["stop_reason"] == "configuration_unavailable"
        assert summary["coverage"] == dict(machine_count=0,manual_count=3,total_count=3,
                                             remaining_count=1,machine_pct=0,total_pct=75)
        assert summary["eligible_count"] == 4 and groups(summary) == {"unclear_status":(2,50)}
        assert decision["review"]["classified"] and decision["review"]["manual_at"]
        assert decision["review"]["error_type"] == "configuration_unavailable"
        assert [x["source_row"] for x in (await a.get(path+"/reviews?unclassified=true")).json()["items"]] == [4]
        for n in (6,7):
            await edit(a,path,rows[n],decision["revision"],[],"no_complaint",422)
        assert len((await a.get(path+"/edits")).json()["items"]) == 3
        assert immutable(db) == initial and all(r.validated_output is None for r in initial)
    scenario(case)


def test_unicode_repeat_and_relevance(scenario):
    async def case(a,b,db):
        text_value = "🙂 Спасибо! Чек не скачивается. 🙃 Чек не скачивается."
        path = await fixture(a,db,[["text"],[text_value]])
        run,rows = await read(a,path)
        row = rows[2]
        bad = await edit(a,path,row,run["revision"],[span(run,"receipt",2,9)])
        assert bad["review"]["problems"][0]["quote"] == "Спасибо"
        start_pos = text_value.rindex("Чек")
        link = span(run,"receipt",start_pos,len(text_value)-1)
        good = await edit(a,path,row,bad["revision"],[link])
        problem, = good["review"]["problems"]
        assert problem["quote"] == "Чек не скачивается" and problem["start"] == start_pos
        assert problem["source"] == "manual"
        assert good["affected_issue_ids"] == [link["issue_id"]]
        both = [link, span(run,"fee",0,1)]
        out = await edit(a,path,row,good["revision"],both,"outside_taxonomy")
        assert out["review"]["problems"][0]["quote"] == "🙂"
        same = await edit(a,path,row,out["revision"],both[::-1],"outside_taxonomy")
        assert out["revision"] == same["revision"]
        assert len((await a.get(path+"/reviews?needs_review=true")).json()["items"]) == 1
    scenario(case)


def test_invalid_ranges_and_bindings(scenario):
    async def case(a,b,db):
        path = await fixture(a,db,[["text"],["  "+"😃"*121]])
        run,rows = await read(a,path)
        row,rev = rows[2],run["revision"]
        other = await fixture(b,db)
        valid = span(run,"phone",2,122)
        foreign = span((await b.get(other)).json(),"phone",2,3)
        for start_pos,end in [(-1,5),(0,0),(0,2),(4,3),(2,123),(120,124),(True,2),(1.2,3),("1",3)]:
            await edit(a,path,row,rev,[span(run,"phone",start_pos,end)],status=422)
        for problems,reason in [([valid,foreign],None),([valid,valid],None),([],None),([],"arbitrary"),
                                ([valid],"no_complaint"),([{**valid,"quote":"raw_marker"}],None)]:
            result = await edit(a,path,row,rev,problems,reason,422)
            assert "raw_marker" not in str(result)
        assert (await read(a,path)) == (run,rows)
        assert not (await a.get(path+"/edits")).json()["items"]
        assert len((await edit(a,path,row,rev,[valid]))["review"]["problems"][0]["quote"]) == 120
    scenario(case)


def test_concurrent_edits_version_and_noop(scenario):
    async def case(a,b,db):
        path = await fixture(a,db)
        run,rows = await read(a,path)
        rev = run["revision"]
        b.cookies.update(a.cookies)
        async def change(client, reason):
            return await client.put(endpoint(path,rows[2]),json=dict(expected_revision=rev,reason=reason,problems=[]))
        responses = await asyncio.gather(change(a,"ambiguous"),change(b,"no_complaint"))
        winner, loser = sorted(responses,key=lambda resp:resp.status_code)
        assert (winner.status_code,loser.status_code) == (200,409)
        assert loser.json()["error"]["current_revision"] == rev+1
        reason = winner.json()["review"]["reason"]
        await edit(a,path,rows[2],rev,[],reason,409)
        repeat = await edit(a,path,rows[2],rev+1,[],reason)
        assert repeat["revision"] == rev+1 and repeat["review"]["manual_at"] == winner.json()["review"]["manual_at"]
        assert len((await a.get(path+"/edits")).json()["items"]) == 1
    scenario(case)


def test_access_and_expiry(scenario):
    async def case(a,b,db):
        path = await fixture(a,db)
        run,rows = await read(a,path)
        await b.get(SESSION)
        await edit(b,path,rows[2],run["revision"],[],"ambiguous",404)
        assert (await b.get(path+"/edits")).status_code == 404
        await edit(a,path,{"id":str(uuid4())},run["revision"],[],"ambiguous",404)
        for headers in ({"Origin":"https://other.example"},{"X-Product-Insight":""}):
            r = await a.put(endpoint(path,rows[2]),headers=headers,json=dict(
                expected_revision=run["revision"],reason="ambiguous",problems=[]))
            assert r.status_code == 403
        await edit(a,path,rows[2],run["revision"],[],"ambiguous")
        with db.begin() as c:
            c.execute(text("UPDATE sessions SET expires_at=now()"))
        await edit(a,path,rows[2],run["revision"],[],"ambiguous",401)
        assert (await a.get(path+"/edits")).status_code == 401
        delete_expired(db)
        with db.connect() as c:
            assert not c.scalar(text("SELECT count(*) FROM edits"))
    scenario(case)


def test_rollback_history_failure(scenario):
    async def case(a,b,db):
        path = await fixture(a,db)
        run,rows = await read(a,path)
        with db.begin() as c:
            c.execute(text("ALTER TABLE edits ADD CONSTRAINT force_failure CHECK (false)"))
        await edit(a,path,rows[2],run["revision"],[],"no_complaint",503)
        assert (await read(a,path)) == (run,rows)
        assert not (await a.get(path+"/edits")).json()["items"]
    scenario(case)
