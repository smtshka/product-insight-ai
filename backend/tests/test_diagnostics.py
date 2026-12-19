"""Exercise the actual public handler without touching the root logger or Render."""
import asyncio
import json
import logging
from datetime import datetime
from io import StringIO
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend import diagnostics, public
from backend.app import worker


@pytest.fixture
def events(monkeypatch):
    for module in (diagnostics, worker):
        monkeypatch.setattr(module, "log", logging.Logger(module.__name__))
    stream = StringIO()
    diagnostics.configure(worker.log, stream=stream)

    def read():
        output = stream.getvalue()
        assert "synthetic-marker" not in output
        result = []
        for line in output.splitlines():
            item = json.loads(line)
            assert set(item) == {"utc", "event", "phase", "mode"}
            assert item["mode"] == "demo"
            assert datetime.fromisoformat(item["utc"]).utcoffset().total_seconds() == 0
            result.append((item["phase"], item["event"]))
        return result

    return read


def test_broken_stream_does_not_dump_exception(events, capsys):
    diagnostics.log.handlers[0].stream.close()
    try:
        raise ValueError("synthetic-marker")
    except ValueError:
        diagnostics.log.error("request_internal_error")
    assert capsys.readouterr().err == ""


def test_allowlist_and_throttle(events, monkeypatch):
    now = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now)
    marker = "synthetic-marker"
    worker.log.error(marker)
    diagnostics.log.warning("request_database_unavailable", marker)
    try:
        raise ValueError(marker)
    except ValueError:
        worker.log.exception("queue_internal_error", stack_info=True)
    now = 59
    worker.log.error("queue_internal_error")
    diagnostics.log.error("request_internal_error")
    now = 60
    worker.log.error("queue_internal_error")
    assert events() == [("worker", "queue_internal_error"), ("http", "request_internal_error"),
                        ("worker", "queue_internal_error")]


@pytest.mark.parametrize("error,code", [(SQLAlchemyError, "queue_database_unavailable"),
                                        (ValueError, "queue_internal_error")])
def test_worker_failure(events, monkeypatch, error, code):
    # Stop on the second pass instead of running the loop indefinitely.
    process = Mock(side_effect=[error("synthetic-marker"), asyncio.CancelledError()])
    monkeypatch.setattr(worker, "process_one", process)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.loop(None))
    assert events() == [("worker", code)]


@pytest.mark.parametrize("failure", ["recovery", "cleanup", None])
def test_startup_phases(events, monkeypatch, failure):
    db = Mock()
    monkeypatch.setattr(public, "configure", lambda: "test.example")
    monkeypatch.setattr(public, "make_engine", lambda: db)
    monkeypatch.setattr(public, "prepare", Mock())
    monkeypatch.setattr(public, "public_app", Mock())
    expected = []
    for phase, module, name in [("recovery", worker, "recover"), ("cleanup", public.main, "delete_expired")]:
        failed = phase == failure
        monkeypatch.setattr(module, name, Mock(side_effect=SQLAlchemyError("synthetic-marker") if failed else None))
        expected.append((phase, f"startup_{phase}_{'failed' if failed else 'complete'}"))
        if failed:
            break
    if failure:
        with pytest.raises(SQLAlchemyError):
            public.bootstrap()
    else:
        public.bootstrap()
    db.dispose.assert_called_once()
    assert events() == expected
