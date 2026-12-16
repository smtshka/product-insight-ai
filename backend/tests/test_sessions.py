import asyncio
import base64
import os
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text

from backend.app.catalog import read_taxonomy
from backend.app.database import make_engine
from backend.app.imports import MAX_FILE
from backend.app.main import create_app, delete_expired
from backend.app.sessions import COOKIE
from backend.prepare import prepare
from backend.tests.test_imports import excel

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")
ORIGIN = "https://test.example"
DATA = "text,id\nЧек не открылся,1".encode()
FIELDS = {"column": "text", "journey": "phone_transfer", "period_from": "2026-01-01",
          "period_to": "2026-01-31", "duplicate_policy": "first_only"}
PREVIEW = "/api/v1/preview"
RUNS = "/api/v1/runs"
SESSION = "/api/v1/session"


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.setenv("APP_ORIGIN", ORIGIN)
    monkeypatch.setenv("SESSION_TTL_HOURS", "2")
    db = make_engine()
    schema = "test_" + uuid4().hex
    with db.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    db.dispose()

    @event.listens_for(db, "connect")
    def isolate(connection, _):
        connection.execute(f"SET search_path TO {schema}")
        connection.commit()

    prepare(db, read_taxonomy())

    def invoke(test, provider=None):
        app = create_app(db, workers=False, provider=provider)

        async def run():
            async with app.router.lifespan_context(app):
                def client():
                    return httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app),
                                             headers={"Origin": ORIGIN, "X-Product-Insight": "1"})
                async with client() as a, client() as b:
                    await test(a, b, db)
        asyncio.run(run())
    try:
        yield invoke
    finally:
        with db.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        db.dispose()


async def send(client, *, data=DATA, fields=FIELDS, path=PREVIEW, name="demo.csv", **kwargs):
    return await client.post(path, files={"file": (name, data)}, data=fields, **kwargs)


def proof(result):
    return dict(FIELDS, fingerprint=result["fingerprint"], request_id=str(uuid4()),
                data_confirmed="true", expected_mode="demo")


def test_cookie_and_expiry(scenario):
    async def case(a, b, db):
        response = await a.get(SESSION)
        assert response.status_code == 200 and response.json()["limits"]["rows"] == 500
        cookie = response.headers["set-cookie"].lower()
        assert all(s in cookie for s in ("httponly", "samesite=lax", "secure", "path=/", "max-age=7200"))
        token = a.cookies[COOKIE]
        assert len(base64.urlsafe_b64decode(token + "=")) == 32
        digest = sha256(token.encode()).hexdigest()
        assert "set-cookie" not in (await a.get(SESSION)).headers
        assert (await send(a)).status_code == 200
        with db.begin() as conn:
            owner = conn.scalar(text("SELECT id FROM sessions WHERE token_hash=:hash"), {"hash": digest})
            assert owner and not conn.scalar(text("SELECT 1 FROM sessions WHERE token_hash=:v"), {"v": token})
            conn.execute(text("UPDATE sessions SET expires_at=now()-interval '1 second' WHERE id=:id"),
                         {"id": owner})
        assert (await send(a)).status_code == 401
        assert (await send(a, path=RUNS)).status_code == 401
        await a.get(SESSION)
        assert a.cookies[COOKIE] != token
        delete_expired(db)
        with db.connect() as conn:
            assert not conn.scalar(text("SELECT 1 FROM import_previews WHERE session_id=:id"), {"id": owner})
    scenario(case)


def test_preview_isolation_and_confirmation(scenario):
    async def case(a, b, db):
        await a.get(SESSION)
        await b.get(SESSION)
        head = (await send(a, fields={})).json()
        assert head["columns"] == ["text", "id"] and not head["fingerprint"]
        result = (await send(a)).json()
        assert result["can_confirm"] and result["eligible_count"] == 1
        args = proof(result)
        for fingerprint in (args["fingerprint"], "0" * 64):
            res = await send(b, path=RUNS, fields={**args, "fingerprint": fingerprint})
            assert res.status_code == 404 and res.json()["error"]["code"] == "preview_not_found"
        accepted = await send(a, path=RUNS, fields=args)
        assert accepted.status_code == 202 and accepted.json()["status"] == "queued"
        assert accepted.json()["revision"] == 0 and accepted.json()["run_id"]
        changed = await send(a, path=RUNS, fields=args, data=DATA+b"2")
        assert changed.status_code == 409 and changed.json()["error"]["code"] == "preview_changed"
        changed = await send(a, path=RUNS, fields={**args, "duplicate_policy": "keep_all"})
        assert changed.status_code == 409
        with db.connect() as conn:
            fields = conn.execute(text("SELECT * FROM import_previews LIMIT 0")).keys()
            assert set(fields) == {"session_id", "fingerprint", "created_at"}
    scenario(case)


def test_origin_and_rate(scenario):
    async def case(a, b, db):
        assert (await send(a)).status_code == 401
        await a.get(SESSION)
        assert (await send(a, headers={"Origin": "https://other.example"})).status_code == 403
        del a.headers["X-Product-Insight"]
        assert (await send(a)).status_code == 403
        a.headers["X-Product-Insight"] = "1"
        for _ in range(5):
            assert (await send(a)).status_code == 200
        limited = await send(a)
        assert limited.status_code == 429 and 0 < int(limited.headers["Retry-After"]) <= 60
    scenario(case)


def test_multipart_and_xlsx(scenario):
    async def case(a, b, db):
        await a.get(SESSION)
        xlsx = excel([["text", "id"], ["Чек не открылся", 1]], extra=True)
        res = await send(a, data=xlsx, name="demo.xlsx")
        assert res.status_code == 200 and res.json()["sheet"] == "Переводы"
        accepted = await send(a, path=RUNS, data=xlsx, name="demo.xlsx", fields=proof(res.json()))
        assert accepted.status_code == 202
        assert (await send(a, data=b"x" * (MAX_FILE + 1))).status_code == 413
        prefix = b"text,id\na,"
        assert (await send(a, data=prefix + b"x" * (MAX_FILE-len(prefix)))).status_code == 200
        assert (await send(a, data=b"x" * (MAX_FILE + 65537))).status_code == 413
    scenario(case)


def test_confirmation_restrictions(scenario):
    async def case(a, b, db):
        await a.get(SESSION)
        result = (await send(a, data=b"text\n\n")).json()
        assert not result["can_confirm"]
        rejected = await send(a, data=b"text\n\n", fields=proof(result), path=RUNS)
        assert rejected.json()["error"]["code"] == "no_eligible_rows"
        args = proof((await send(a)).json())
        rejected = await send(a, path=RUNS, fields={**args, "data_confirmed": "false"})
        assert rejected.status_code == 422
        rejected = await send(a, path=RUNS, fields={**args, "period_to": "2026-02-01"})
        assert rejected.status_code == 409
    scenario(case)
