"""Mounted read-only for a single local Compose process. No HTTP mode switch."""
import asyncio
from contextlib import asynccontextmanager
from getpass import getpass, GetPassWarning
from hashlib import sha256
import os
import sys
from threading import Lock
from uuid import uuid4
import warnings

import httpx
from starlette.responses import JSONResponse
import uvicorn

from backend.app import sessions, worker
from backend.app.classification import CallLimits
from backend.app.database import make_engine
from backend.app.main import cleanup_sessions, create_app
from backend.app.mozg import Dataset, _ChatCompletions
from local_live.__main__ import DB, ORIGIN


# Only the isolated database receives the accounting writes required by the worker.
GRANTS = """
GRANT SELECT, INSERT (day_utc), UPDATE (reserved_calls, used_calls, confirmed_tokens, unknown_calls)
    ON daily_usage TO insight_app;
GRANT SELECT, INSERT (claim_id, run_id, budget_day, review_ids, kind, is_repair, model_version, prompt_version),
    UPDATE (sent_or_possible, state, finished_at, duration_ms, input_tokens, output_tokens,
            error_type, usage_unknown, violations) ON calls TO insight_app;
GRANT SELECT, UPDATE (unresolved, payment_required, retry_at, reconciliation, review_required)
    ON usage_hold TO insight_app;
GRANT UPDATE (reserved_calls, used_calls, confirmed_tokens, unknown_calls) ON runs TO insight_app;
GRANT UPDATE (budget_waits, repair_used, repair_code, batch_cap) ON reviews TO insight_app;
"""


def check_profile(role):
    if (os.getenv("RENDER") or os.getenv("DATABASE_URL") or os.getenv("POSTGRES_HOST") != "db"
            or os.getenv("POSTGRES_USER") != role or os.getenv("POSTGRES_DB") != DB):
        raise SystemExit("local_database_required")
    engine = make_engine()
    try:
        with engine.begin() as conn:
            if conn.exec_driver_sql("SELECT current_database(), current_user").one() != (DB, role):
                raise SystemExit("local_database_required")
            if role == "insight_migrator":
                conn.exec_driver_sql(GRANTS)
    finally:
        engine.dispose()


class Uploads(_ChatCompletions):
    def __init__(self, transport, calls):
        if not 1 <= calls <= 20:
            raise ValueError("invalid_local_budget")
        super().__init__(transport=transport, datasets=(), parallelism=1,
                         limits=CallLimits(per_run=calls, per_day=calls))
        # Never resume a previous operator's pending uploads with a new API key.
        self.version_id = "local." + uuid4().hex
        self.lock = Lock()

    def approve(self, data, column, result):
        if not column:
            return None  # Reading headers, no admission.
        item = Dataset(self.version_id, sha256(data).hexdigest(), column,
                       result["delimiter"], result["sheet"])
        with self.lock:
            if item not in self.datasets:
                self.datasets += (item,)
        return item


def local_app(transport, calls):
    check_profile("insight_app")
    if os.getenv("APP_ORIGIN") != ORIGIN or os.getenv("APP_MODE") != "demo":
        raise SystemExit("invalid_local_origin")
    provider = Uploads(transport, calls)
    if not provider.configured():
        raise SystemExit("missing_key")
    # Use the existing HTTP routes, validators and persistence, with no demo workers.
    app = create_app(workers=False)
    app.state.provider = provider
    app.state.mode = "live"
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original(app):
            engine = app.state.engine
            await asyncio.to_thread(worker.recover, engine, provider)
            tasks = [asyncio.create_task(job) for job in (
                cleanup_sessions(engine, provider), worker.loop(engine, provider=provider),
                worker.loop(engine, provider=provider, maintenance=True))]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app.router.lifespan_context = lifespan

    @app.middleware("http")
    async def guard(request, call_next):
        path = request.url.path
        if not path.startswith("/health/") and (
            request.headers.get("host") != ORIGIN.split("//")[1]
            or request.headers.get("origin", ORIGIN) != ORIGIN
            or path in ("/docs", "/openapi.json", "/redoc")
            or (request.method == "POST" and path.rstrip("/") == "/api/v1/runs"
                and request.headers.get("x-confirm-mozg") != "paid")
        ):
            return JSONResponse({"error": {"message": "Требуется локальное подтверждение Mozg AI."}}, 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; form-action 'self'; connect-src 'self'"
        response.headers["Cache-Control"] = "no-store"
        return response

    return app


def main():
    if sys.argv[1:] == ["grant"]:
        check_profile("insight_migrator")
        return
    if (len(sys.argv) != 3 or sys.argv[1] != "--allow-paid" or not sys.stdin.isatty()
            or sys.argv[2] not in {str(n) for n in range(1, 21)}):
        raise SystemExit("explicit_local_permission_required")
    calls = int(sys.argv[2])
    print(f"Только синтетические отзывы. Максимум {calls} вызовов на запуск и за сутки UTC.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)  # No fallback to echoed input.
        key = getpass("Введите ключ Mozg AI с отдельным лимитом кредитов (ввод скрыт): ").strip()
    if not key or not key.isascii() or any(not 33 <= ord(c) <= 126 for c in key):
        raise SystemExit("invalid_key")
    os.environ["MOZG_API_KEY"] = key
    sessions.COOKIE = "insight_local_live"
    with httpx.HTTPTransport(retries=0, trust_env=False) as transport:
        app = local_app(transport, calls)
        print(f"Откройте {ORIGIN}/ · Завершение Ctrl+C")
        # Only the loopback port specified by the launcher is published on the host.
        uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit("local_live_failed: " + type(exc).__name__) from None
