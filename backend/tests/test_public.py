"""Public entry point only, with synthetic settings and a dedicated schema."""
import os
import secrets
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import URL, text
from sqlalchemy.exc import SQLAlchemyError

from backend import public
from backend.app import worker
from backend.app.import_api import MAX_BODY
from backend.tests.test_diagnostics import events
from backend.tests.test_runs import start
from backend.tests.test_sessions import ORIGIN, PREVIEW, RUNS, SESSION, scenario, send

requires_db = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")


@pytest.fixture
def settings(monkeypatch):
    password = secrets.token_hex(8) + "@"
    url = URL.create("postgresql", username="test", password=password, host="dpg-test",
                     port=5432, database="insight")
    for name in tuple(os.environ):
        if name.endswith(("_API_KEY", "_API_TOKEN")):
            monkeypatch.delenv(name)
    for name, value in dict(RENDER_EXTERNAL_HOSTNAME="test-demo.onrender.com", APP_MODE="demo",
                            PGSSLMODE="require", SESSION_TTL_HOURS="24",
                            DATABASE_URL=url.render_as_string(hide_password=False)).items():
        monkeypatch.setenv(name, value)
    for key in ("APP_ORIGIN", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD",
                "POSTGRES_DB"):
        monkeypatch.setenv(key, "unused")
    return password


def test_render_origin_and_database(settings):
    assert public.configure() == "test-demo.onrender.com"
    assert os.environ["APP_ORIGIN"] == "https://test-demo.onrender.com"
    assert os.environ["POSTGRES_HOST"] == "dpg-test"
    assert os.environ["POSTGRES_PASSWORD"] == settings


@pytest.mark.parametrize("name,value", [
    ("MOZG_API_KEY", "unused"), ("OPENAI_API_KEY", "unused"), ("LLM_API_KEY", "unused"),
    ("APP_MODE", "live"), ("SESSION_TTL_HOURS", "48"), ("PGSSLMODE", "disable"),
    ("RENDER_EXTERNAL_HOSTNAME", "test.onrender.com.example"),
    ("external_host", "dpg-test.example"),
])
def test_fail_closed(settings, monkeypatch, name, value):
    if name == "external_host":
        monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"].replace("dpg-test", value))
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="invalid_"):
        public.configure()


@asynccontextmanager
async def clients(db):
    app = public.public_app("test.example", db, workers=False)
    transport = httpx.ASGITransport(app=app)

    def client():
        return httpx.AsyncClient(base_url=ORIGIN, transport=transport,
                                 headers={"Origin": ORIGIN, "X-Product-Insight": "1"})

    async with app.router.lifespan_context(app), client() as a, client() as b:
        yield a, b


@requires_db
def test_public_https_and_ownership(scenario, monkeypatch):
    monkeypatch.setenv("SESSION_TTL_HOURS", "24")

    async def case(_, __, db):
        async with clients(db) as (a, b):
            for path, state in [("live", "alive"), ("ready", "ready")]:
                assert (await a.get("/health/" + path)).json() == {"mode": "demo", "status": state}
            for path in ("/openapi.json", "/docs", "/redoc", "/.env"):
                assert (await a.get(path)).status_code == 404
            assert (await a.get(SESSION, headers={"Host": "other.example"})).status_code == 400
            response = await a.get(SESSION)
            assert all(flag in response.headers["set-cookie"].lower() for flag in
                       ("secure", "httponly", "samesite=lax", "max-age=86400", "path=/"))
            assert response.headers["cache-control"] == "no-store"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert (await send(a, headers={"Origin": "https://other.example",
                                          "X-Forwarded-Host": "other.example"})).status_code == 403
            assert (await send(a, headers={"X-Product-Insight": "0"})).status_code == 403
            path = await start(a)
            assert worker.process_one(db)
            assert (await a.get(path)).json()["mode"] == "demo"
            assert (await b.get(path)).status_code == 401
            await b.get(SESSION)
            assert (await b.get(path)).status_code == 404
            with db.connect() as conn:
                assert conn.scalar(text("SELECT count(*) FROM calls")) == 0
    scenario(case)


@requires_db
def test_public_limits_and_safe_errors(scenario, monkeypatch, events):
    async def case(_, __, db):
        async with clients(db) as (a, b):
            await a.get(SESSION)
            assert (await a.post(PREVIEW, content=b"x" * (MAX_BODY + 1))).status_code == 413
            assert (await a.put(RUNS, content=b"x" * (public.WRITE_LIMIT + 1))).status_code == 413
            for _ in range(5):
                assert (await send(a)).status_code == 200
            assert (await send(a)).status_code == 429
            await b.get(SESSION)
            monkeypatch.setattr(public, "STORAGE_THRESHOLD", 0)
            assert (await send(b)).status_code == 503

            def broken(_):
                raise ValueError("untrusted synthetic value")

            monkeypatch.setattr(public, "storage_full", broken)
            error = await send(b)
            assert error.status_code == 500 and error.json()["error"]["code"] == "internal_error"
            assert "untrusted" not in error.text and "ValueError" not in error.text

            def unavailable(_):
                raise SQLAlchemyError("synthetic-marker")

            monkeypatch.setattr(public, "storage_full", unavailable)
            error = await send(b)
            assert error.status_code == 503 and "synthetic-marker" not in error.text
            assert events() == [("http", "request_internal_error"), ("http", "request_database_unavailable")]
            monkeypatch.setitem(public.LIMITS, "session", 2)
            b.cookies.clear()
            blocked = await b.get(SESSION, headers={"X-Forwarded-For": "192.0.2.1"})
            assert blocked.status_code == 429 and blocked.headers["retry-after"] == "60"
            assert (await b.get("/health/ready")).status_code == 200
    scenario(case)


def test_sliding_window(monkeypatch):
    now = 0
    monkeypatch.setattr(public.time, "monotonic", lambda: now)
    limits = public.Windows()
    for _ in range(20):
        assert limits.allow("upload")
    now = 59
    assert not limits.allow("upload")
    assert limits.allow("edit")
    now = 60
    assert limits.allow("upload")
