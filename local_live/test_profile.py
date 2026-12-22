"""Offline gates for the separately mounted operator profile."""
from types import SimpleNamespace
import asyncio
import sys

import httpx
import pytest

from backend.app import mozg
from backend.app.main import create_app
from local_live import __main__ as launcher, server


@pytest.mark.parametrize("args", [["--calls", "1"], ["--allow-paid", "--calls", "21"],
                                  ["--allow-paid", "--calls", "0"]])
def test_explicit_permission_and_budget(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["local_live", *args])
    monkeypatch.setattr(launcher, "compose", lambda: pytest.fail("unexpected Docker access"))
    with pytest.raises(SystemExit) as exc:
        launcher.main()
    assert exc.value.code == 2


def test_reject_other_database(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "insight")
    with pytest.raises(SystemExit, match="local_database_required"):
        server.check_profile("insight_app")


def test_local_upload_grant_expires(monkeypatch):
    monkeypatch.setenv("MOZG_API_KEY", "mock-only")
    monkeypatch.setenv("APP_MODE", "demo")
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected generation"))
    provider = server.Uploads(transport, 2)
    with pytest.raises(RuntimeError, match="configuration_unavailable"):
        create_app(provider=provider)
    dataset = provider.approve(b"example", "text", dict(sheet=None, delimiter=","))
    run = SimpleNamespace(model_version=mozg.MODEL, rules_version=mozg.VERSION,
                          schema_version=mozg.SCHEMA, taxonomy_version=provider.taxonomy.version,
                          prompt_version=provider.version, dataset_version=dataset.version,
                          dataset_hash=dataset.digest, column_name="text", delimiter=",", sheet=None)
    assert provider.matches(run)
    other = server.Uploads(transport, 2)
    other.approve(b"example", "text", dict(sheet=None, delimiter=","))
    assert not other.matches(run)
    run.column_name = "other"
    assert not provider.matches(run)


def test_no_generation_without_local_consent(monkeypatch):
    monkeypatch.setenv("MOZG_API_KEY", "mock-only")
    monkeypatch.setenv("APP_MODE", "demo")
    monkeypatch.setenv("APP_ORIGIN", server.ORIGIN)
    monkeypatch.setattr(server, "check_profile", lambda role: None)
    app = server.local_app(httpx.MockTransport(lambda _: pytest.fail("unexpected generation")), 1)

    async def verify():
        async with httpx.AsyncClient(base_url=server.ORIGIN, transport=httpx.ASGITransport(app=app)) as client:
            assert (await client.get("/api/v1/taxonomy")).json()["mode"] == "live"
            assert (await client.get("/api/v1/taxonomy", headers={"Host": "invalid"})).status_code == 403
            assert (await client.post("/api/v1/runs")).status_code == 403
            assert (await client.post("/api/v1/runs", headers={
                "Origin": "https://invalid.example", "X-Confirm-Mozg": "paid"
            })).status_code == 403
    asyncio.run(verify())
