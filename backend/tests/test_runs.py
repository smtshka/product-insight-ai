import asyncio
import csv
import os
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.app import worker
from backend.app.main import delete_expired
from backend.tests.test_imports import excel
from backend.tests.test_sessions import DATA, FIELDS, RUNS, SESSION, proof, scenario, send

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")
C01 = [
    ["text", "id"],
    ["Перевод отправил, статус неясен. Не могу скачать чек.", 1],
    ["Отправил перевод, не вижу статус. Статус так и не появился.", 2],
    ["После отправки не могу открыть чек, непонятно, прошёл ли перевод.", 3],
    ["Всё прошло отлично.", 4],
    ["ВСЁ   ПРОШЛО ОТЛИЧНО.", 5],
    [None, 6],
]


def as_csv(rows):
    buf = StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


async def setup(client, data=DATA, name="demo.csv", policy="first_only"):
    await client.get(SESSION)
    opts = dict(FIELDS, duplicate_policy=policy)
    preview = await send(client, data=data, name=name, fields=opts)
    assert preview.status_code == 200
    return dict(data=data, name=name, path=RUNS, fields={**proof(preview.json()), **opts})


async def start(client, *args):
    response = await send(client, **await setup(client, *args))
    assert response.status_code == 202
    return RUNS + "/" + response.json()["run_id"]


def parallel(fn):
    barrier = Barrier(2)

    def invoke():
        barrier.wait(timeout=5)
        return fn()

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(lambda _: invoke(), range(2)))


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
@pytest.mark.parametrize("policy,n,shares", [("first_only", 4, [75, 50]), ("keep_all", 5, [60, 40])])
def test_control_example(scenario, fmt, policy, n, shares):
    async def case(a, b, db):
        data = excel(C01) if fmt == "xlsx" else as_csv(C01)
        path = await start(a, data, "c01." + fmt, policy)
        assert (await a.get(path)).json()["counts"]["pending"] == n
        assert worker.process_one(db)
        run = (await a.get(path)).json()
        assert run["status"] == "completed" and run["revision"] == 2
        assert run["eligible_count"] == n == run["coverage"]["total_count"]
        assert [g["key"] for g in run["groups"]] == ["result/unclear_status/transfer","result/unavailable/receipt"]
        assert [g["count"] for g in run["groups"]] == [3, 2]
        assert [g["share_pct"] for g in run["groups"]] == shares
        rows = (await a.get(path+"/reviews")).json()["items"]
        assert len(rows) == 6 and rows[4]["duplicate_of"] == rows[3]["id"]
        assert rows[5]["exclusion_reason"] == "empty"
        assert rows[4]["status"] == ("succeeded" if n == 5 else "excluded_duplicate")
        assert [len(r["problems"]) for r in rows] == [2,1,2,0,0,0]
        assert rows[3]["reason"] == "no_complaint"
        selected = (await a.get(path+"/reviews", params={"issue_id": run["groups"][1]["issue_id"]})).json()
        assert [r["source_row"] for r in selected["items"]] == [2,4]
        assert all(len(r["problems"]) == 2 for r in selected["items"])
        assert selected["revision"] == run["revision"]
    scenario(case)


def test_idempotent_concurrent_admission(scenario):
    async def case(a,b,db):
        args = await setup(a)
        first, second = await asyncio.gather(send(a, **args), send(a, **args))
        assert first.status_code == second.status_code == 202 and first.json() == second.json()
        assert first.json()["revision"] == 0
        args["fields"]["request_id"] = str(uuid4())
        assert (await send(a, **args)).status_code == 429
        with db.connect() as c:
            for table, count in (("runs",1),("issues",7),("reviews",1)):
                assert c.scalar(text(f"SELECT count(*) FROM {table}")) == count
    scenario(case)


def test_repeat_after_completion_and_conflict(scenario):
    async def case(a,b,db):
        args = await setup(a)
        first = await send(a, **args)
        assert worker.process_one(db)
        again = await send(a, **args)
        assert again.status_code == 202 and again.json()["run_id"] == first.json()["run_id"]
        other = await setup(a, DATA+b"2")
        other["fields"]["request_id"] = args["fields"]["request_id"]
        assert (await send(a, **other)).status_code == 409
        assert len((await a.get(RUNS)).json()["items"]) == 1
    scenario(case)


def test_claim_delivery_and_history(scenario):
    async def case(a,b,db):
        data = as_csv([["text"], *[[f"🙂 {i} Чек не скачивается. Чек не скачивается."] for i in range(7)]])
        path = await start(a, data)
        batches = [x for x in parallel(lambda: worker.claim(db)) if x]
        assert len(batches) == 1
        batch = batches[0]
        assert len(batch.rows) == 5
        assert (await a.get(path)).json()["counts"]["processing"] == 5
        result = worker.evaluate(batch)
        assert sorted(parallel(lambda: worker.finish(db,batch,result))) == [False, True]
        partial = (await a.get(path)).json()
        assert partial["status"] == "running" and partial["revision"] == 2
        assert partial["groups"][0]["count"] == 5 and partial["eligible_count"] == 7
        assert worker.process_one(db)
        assert not worker.finish(db,batch,result)
        item = (await a.get(RUNS)).json()["items"][0]
        assert item["revision"] == 4 and item["status"] == "completed"
        assert item["coverage"]["machine_count"] == 7 and item["mode"] == "demo"
        reviews = (await a.get(path+"/reviews")).json()["items"]
        for row in reviews:
            link, = row["problems"]
            assert link["start"] == 4 and link["source"] == "demo"
            assert row["original_text"][link["start"]:link["end"]] == link["quote"] == "Чек не скачивается"
        with db.connect() as c:
            assert c.scalar(text("SELECT count(*) FROM review_issues")) == 7
            assert c.scalar(text("SELECT count(*) FROM reviews WHERE validated_output IS NOT NULL")) == 7
        new = await start(a, data)
        assert worker.process_one(db) and worker.process_one(db)
        history = (await a.get(RUNS)).json()["items"]
        assert [RUNS+"/"+r["run_id"] for r in history] == [new,path]
        rows = (await a.get(new+"/reviews")).json()["items"]
        assert [[p["quote"] for p in r["problems"]] for r in rows] == [
            [p["quote"] for p in r["problems"]] for r in reviews]
    scenario(case)


def test_isolation_ttl_and_cascade(scenario):
    async def case(a,b,db):
        path = await start(a)
        await b.get(SESSION)
        assert (await b.get(RUNS)).json()["items"] == []
        for url in (path,path+"/reviews",RUNS+"/"+str(uuid4())):
            assert (await b.get(url)).status_code == 404
        assert worker.process_one(db)
        with db.begin() as c:
            c.execute(text("UPDATE sessions SET expires_at=now()-interval '1 second'"))
        for url in (path,path+"/reviews",RUNS):
            assert (await a.get(url)).status_code == 401
        delete_expired(db)
        with db.connect() as c:
            for table in ("runs","reviews","issues","review_issues"):
                assert not c.scalar(text(f"SELECT count(*) FROM {table}"))
    scenario(case)


def test_lease_recovery_and_stale_delivery(scenario):
    async def case(a,b,db):
        path = await start(a)
        previous = None
        for attempt in range(3):
            batch = worker.claim(db)
            assert batch
            if previous:
                assert previous.claim_id != batch.claim_id and previous.rows == batch.rows
                assert not worker.finish(db,previous,worker.evaluate(previous))
                snapshot = (await a.get(path)).json()
                assert snapshot["counts"]["processing"] == 1
                assert snapshot["revision"] == attempt * 2 + 1 and not snapshot["groups"]
            previous = batch
            worker.recover(db)
            assert not worker.claim(db)
            with db.begin() as c:
                c.execute(text("UPDATE reviews SET lease_until=now()"))
            assert not worker.finish(db,batch,worker.evaluate(batch))
            worker.recover(db)
            assert not worker.finish(db,batch,worker.evaluate(batch))
            with db.begin() as c:
                c.execute(text("UPDATE reviews SET next_attempt_at=now()"))
        run = (await a.get(path)).json()
        assert run["status"] == "failed" and run["stop_reason"] == "lease_expired"
        assert run["revision"] == 6 and run["coverage"]["remaining_count"] == 1
    scenario(case)


def test_result_transaction_does_not_leave_partial_links(scenario):
    async def case(a, b, db):
        path = await start(a, as_csv(C01))
        batch = worker.claim(db)
        result = worker.evaluate(batch)
        with db.begin() as conn:
            conn.execute(text("ALTER TABLE review_issues ADD CONSTRAINT force_failure CHECK (false)"))
        with pytest.raises(IntegrityError):
            worker.finish(db, batch, result)
        detail = (await a.get(path)).json()
        assert detail["revision"] == 1 and detail["counts"]["processing"] == 4
        assert detail["groups"] == []
        with db.begin() as conn:
            assert not conn.scalar(text("SELECT count(*) FROM reviews WHERE validated_output IS NOT NULL"))
            conn.execute(text("ALTER TABLE review_issues DROP CONSTRAINT force_failure"))
        assert worker.finish(db, batch, result)
        assert not worker.finish(db, batch, result)
        final = (await a.get(path)).json()
        assert final["status"] == "completed" and final["revision"] == 2
        assert [g["count"] for g in final["groups"]] == [3, 2]
    scenario(case)


def test_partial_and_batch_char_cap(scenario):
    async def case(a,b,db):
        path = await start(a,as_csv([["text"],["a"*2000],["b"*2000],["c"]]))
        batch = worker.claim(db)
        assert len(batch.rows) == 2
        assert worker.finish(db,batch,worker.evaluate(batch))
        assert worker.finish(db,worker.claim(db),None)
        run = (await a.get(path)).json()
        assert run["status"] == "partial" and run["coverage"]["total_count"] == 2
        assert run["eligible_count"] == 3 and run["needs_review_count"] == 2
        assert len((await a.get(path+"/reviews?unclassified=true")).json()["items"]) == 1
    scenario(case)


def test_foreign_keys_and_missing_rules(scenario):
    async def case(a,b,db):
        path = await start(a)
        other = await start(b)
        one, two = worker.claim(db), worker.claim(db)
        assert one.run_id != two.run_id and not worker.claim(db)
        with pytest.raises(IntegrityError), db.begin() as c:
            c.execute(text("""
                INSERT INTO review_issues
                SELECT :run,:review,id,0,1,'demo' FROM issues WHERE run_id=:other LIMIT 1
            """), dict(run=one.run_id,review=one.rows[0].id,other=two.run_id))
        assert worker.finish(db,one,worker.evaluate(one))
        assert worker.finish(db,two,worker.evaluate(two))
        issue = (await a.get(path)).json()["issues"][0]["issue_id"]
        assert (await b.get(other+"/reviews?issue_id="+issue)).status_code == 404
        new = await start(a)
        with db.begin() as c:
            c.execute(text("UPDATE runs SET rules_version='unavailable' WHERE status='queued'"))
        assert not worker.claim(db)
        assert (await a.get(new)).json()["stop_reason"] == "configuration_unavailable"
    scenario(case)


def test_ten_active_runs_and_two_claims(scenario):
    async def case(a,b,db):
        requests = []
        for _ in range(11):
            a.cookies.clear()
            args = await setup(a)
            requests.append(send(a, **args, headers={"Cookie": "insight_session=" + a.cookies["insight_session"]}))
        responses = await asyncio.gather(*requests)
        assert sorted(r.status_code for r in responses) == [202]*10 + [429]
        assert all(r.headers["Retry-After"] for r in responses if r.status_code == 429)
        first = worker.claim(db)
        second = worker.claim(db)
        assert first.run_id != second.run_id and not worker.claim(db)
        assert worker.finish(db,first,worker.evaluate(first))
        assert worker.claim(db)
    scenario(case)


def test_transaction_rolls_back_on_insert_error(scenario):
    async def case(a,b,db):
        args = await setup(a)
        with db.begin() as conn:
            conn.execute(text("ALTER TABLE reviews ADD CONSTRAINT force_failure CHECK (false)"))
        assert (await send(a,**args)).status_code == 503
        with db.begin() as conn:
            assert not conn.scalar(text("SELECT count(*) FROM runs"))
            assert not conn.scalar(text("SELECT count(*) FROM issues"))
            conn.execute(text("ALTER TABLE reviews DROP CONSTRAINT force_failure"))
        assert (await send(a,**args)).status_code == 202
    scenario(case)


def test_mixed_seven_and_uncertain(scenario):
    async def case(a,b,db):
        sample = ("Получатель не найден. Банк не найден. Не приходит код. Комиссия непонятна. "
                  "Ошибка отправки. Отправил перевод, статус неясен. Не открывается чек. "
                  "Хочу запланировать перевод.")
        data = as_csv([["text"],[sample],["Не вижу статус"],["Всё получилось"]])
        path = await start(a,data)
        assert worker.process_one(db)
        run = (await a.get(path)).json()
        assert len(run["groups"]) == 7 and all(g["share_pct"] == 33.3 for g in run["groups"])
        reviews = (await a.get(path + "/reviews?needs_review=true")).json()["items"]
        assert len(reviews) == 2 and len(reviews[0]["problems"]) == 7
        assert reviews[0]["reason"] == "outside_taxonomy" and reviews[1]["reason"] == "ambiguous"
    scenario(case)


def test_expiry_while_processing(scenario):
    async def case(a,b,db):
        await start(a)
        batch = worker.claim(db)
        with db.begin() as c:
            c.execute(text("UPDATE sessions SET expires_at=now()"))
        delete_expired(db)
        assert not worker.finish(db,batch,worker.evaluate(batch))
        with db.connect() as c:
            assert c.scalar(text("SELECT stop_reason FROM runs")) == "session_expired"
            assert not c.scalar(text("SELECT count(*) FROM review_issues"))
        delete_expired(db)
        with db.connect() as c:
            assert not c.scalar(text("SELECT count(*) FROM sessions"))
    scenario(case)
