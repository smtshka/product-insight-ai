import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from .catalog import ROOT, demo_examples, read_taxonomy
from .mozg import Mozg
from .classification import CallLimits
from .database import is_ready, make_engine
from .errors import ApiError, api_error
from .import_api import router
from . import budget, cards, edits, runs, worker


async def cleanup_sessions(engine, provider):
    while True:
        await asyncio.sleep(3600)
        try:
            await asyncio.to_thread(delete_expired, engine, provider)
        except SQLAlchemyError:
            continue


def delete_expired(engine, provider=None):
    budget.recover(engine, provider)
    with engine.begin() as conn:
        conn.execute(text("SELECT singleton FROM usage_hold FOR UPDATE"))
        conn.execute(text("""
            SELECT r.id FROM runs r JOIN sessions s ON s.id=r.session_id
            WHERE s.expires_at<=clock_timestamp() ORDER BY r.id FOR UPDATE OF r
        """))
        conn.execute(text("""
            DELETE FROM sessions s WHERE expires_at <= clock_timestamp()
            AND NOT EXISTS (SELECT FROM runs WHERE session_id=s.id AND (status IN ('queued','running') OR reserved_calls>0))
        """))


def create_app(engine: Engine | None = None, *, workers: bool = True, provider: Mozg | None = None) -> FastAPI:
    if os.getenv("APP_MODE", "demo") != "demo" or (provider is not None and type(provider) is not Mozg):
        raise RuntimeError("configuration_unavailable")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = engine if engine is not None else make_engine()
        tasks = []
        if workers and isinstance(app.state.engine, Engine):
            await asyncio.to_thread(worker.recover, app.state.engine, provider)
            tasks.append(asyncio.create_task(cleanup_sessions(app.state.engine, provider)))
            tasks.append(asyncio.create_task(worker.loop(app.state.engine, maintenance=True, provider=provider)))
            tasks.extend(asyncio.create_task(worker.loop(app.state.engine, provider=provider)) for _ in range(2))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if engine is None:
                app.state.engine.dispose()

    app = FastAPI(title="Product Insight AI", lifespan=lifespan)
    app.state.provider = provider
    app.state.mode = "live" if provider else "demo"
    app.state.call_limits = CallLimits.from_env()
    app.add_exception_handler(ApiError, api_error)
    app.include_router(router)
    app.include_router(runs.router)
    app.include_router(edits.router)
    app.include_router(cards.router)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc):
        return await api_error(request, ApiError("invalid_request", "Проверьте параметры запроса."))

    @app.middleware("http")
    async def private_api(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/runs"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request: Request, exc):
        return await api_error(request, ApiError("database_unavailable",
                                                "База данных временно недоступна.", 503))

    taxonomy = read_taxonomy()
    examples = {entry["keys"][0]: entry["text"] for entry in reversed(demo_examples())
                if len(entry["keys"]) == 1}

    @app.get("/health/live")
    def live():
        return {"status": "alive", "mode": app.state.mode}

    @app.get("/health/ready")
    def ready(response: Response):
        if not is_ready(app.state.engine, taxonomy):
            response.status_code = 503
            return {"status": "not_ready", "mode": app.state.mode}
        return {"status": "ready", "mode": app.state.mode}

    @app.get("/api/v1/taxonomy")
    def catalog():
        return {
            "mode": app.state.mode,
            "version": taxonomy.version,
            "items": [
                {"key": key, "category": category.title, "title": entity.title,
                 "definition": entity.definition, "include": sub.include, "exclude": sub.exclude,
                 "hypothesis": entity.hypothesis, "question": entity.question,
                 "example": examples[key]}
                for key, category, sub, entity in taxonomy.entries()
            ],
        }

    dist = ROOT / "frontend" / "dist"
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
