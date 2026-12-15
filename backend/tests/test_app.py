import asyncio
import os
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from backend.app.catalog import demo_examples, read_taxonomy
from backend.app.database import make_engine
from backend.app.main import create_app
from backend.prepare import prepare


def request(app, path):
    async def get():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.get(path)
    return asyncio.run(get())


def test_liveness_independent_of_database():
    db = Mock()
    db.connect.side_effect = OperationalError(None, None, Exception("private"))
    app = create_app(db)
    live = request(app, "/health/live")
    assert live.status_code == 200 and live.json() == {"status": "alive", "mode": "demo"}
    db.connect.assert_not_called()
    ready = request(app, "/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "not_ready", "mode": "demo"}


def test_no_live_substitution(monkeypatch):
    monkeypatch.setenv("APP_MODE", "live")
    with pytest.raises(RuntimeError, match="configuration_unavailable"):
        create_app(Mock())


def test_catalog_and_examples():
    response = request(create_app(Mock()), "/api/v1/taxonomy")
    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "demo" and data["version"] == "transfers.v1"
    expected = {
        "recipient/not_found/phone", "recipient/not_found/bank",
        "confirmation/missing_code/sms", "confirmation/unclear_fee/fee",
        "sending/rejected/transfer", "result/unclear_status/transfer",
        "result/unavailable/receipt",
    }
    assert len(data["items"]) == 7
    assert {item["key"] for item in data["items"]} == expected
    assert all(item["example"] for item in data["items"])
    examples = demo_examples()
    assert all(set(row["keys"]) <= expected for row in examples)
    assert any(len(row["keys"]) > 1 for row in examples)
    assert {row["reason"] for row in examples} == {
        None, "outside_taxonomy", "ambiguous", "no_complaint"
    }


@pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")
def test_migration_ready_and_version_conflict():
    db = make_engine()
    try:
        taxonomy = read_taxonomy()
        prepare(db, taxonomy)
        prepare(db, taxonomy)
        app = create_app(db)
        ready = request(app, "/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready", "mode": "demo"}
        taxonomy.categories[0].title += "!"
        with pytest.raises(RuntimeError, match="taxonomy_version_conflict"):
            prepare(db, taxonomy)
        assert request(app, "/health/ready").status_code == 200
    finally:
        db.dispose()
