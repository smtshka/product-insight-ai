"""Isolated subprocess for exercising real process loss in a disposable test schema."""

import os
import re
import sys

from sqlalchemy import event

from backend.app import budget, worker
from backend.app.database import make_engine
from backend.tests.test_live import response, setup


def main(schema, action):
    if os.getenv("RUN_DB_TESTS") != "1" or not re.fullmatch(r"test_[0-9a-f]{32}", schema):
        raise SystemExit(2)
    os.environ["MOZG_API_KEY"] = "synthetic-only"
    engine = make_engine()

    @event.listens_for(engine, "connect")
    def isolate(connection, _):
        connection.execute(f"SET search_path TO {schema}")
        connection.commit()

    provider, requests = setup(response())
    if action in ("reserve", "lose"):
        batch = worker.claim(engine, provider)
        assert batch and budget.reserve(engine, batch, provider)
        if action == "lose":
            assert budget.dispatch(engine, batch, provider)
            reply = provider.generate(batch, provider.payload(batch))
            assert reply.usage and len(requests) == 1
        os._exit(73)  # No cleanup, no delivery of the response.
    if action == "no_config":
        worker.recover(engine)
    else:
        worker.recover(engine, provider)
        if action == "blocked":
            assert not worker.process_one(engine, provider)
    assert not requests
    engine.dispose()


if __name__ == "__main__":
    main(*sys.argv[1:])
