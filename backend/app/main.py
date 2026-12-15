import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from .catalog import ROOT, demo_examples, read_taxonomy
from .database import is_ready, make_engine
from .errors import ApiError, api_error
from .import_api import router


async def cleanup_sessions(engine):
    while True:
        await asyncio.sleep(3600)
        try:
            await asyncio.to_thread(delete_expired, engine)
        except SQLAlchemyError:
            continue


def delete_expired(engine):
    # Day 2 has no runs or reservations. Revisit before enabling background work.
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM sessions WHERE expires_at <= clock_timestamp()"))


def create_app(engine: Engine | None = None) -> FastAPI:
    if os.getenv("APP_MODE", "demo") != "demo":
        raise RuntimeError("configuration_unavailable")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = engine if engine is not None else make_engine()
        cleanup = asyncio.create_task(cleanup_sessions(app.state.engine))
        try:
            yield
        finally:
            cleanup.cancel()
            await asyncio.gather(cleanup, return_exceptions=True)
            if engine is None:
                app.state.engine.dispose()

    app = FastAPI(title="Product Insight AI", lifespan=lifespan)
    app.add_exception_handler(ApiError, api_error)
    app.include_router(router)

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request: Request, exc):
        return await api_error(request, ApiError("database_unavailable",
                                                "База данных временно недоступна.", 503))

    taxonomy = read_taxonomy()
    examples = {entry["keys"][0]: entry["text"] for entry in reversed(demo_examples())
                if len(entry["keys"]) == 1}

    @app.get("/health/live")
    def live():
        return {"status": "alive", "mode": "demo"}

    @app.get("/health/ready")
    def ready(response: Response):
        if not is_ready(app.state.engine, taxonomy):
            response.status_code = 503
            return {"status": "not_ready", "mode": "demo"}
        return {"status": "ready", "mode": "demo"}

    @app.get("/api/v1/taxonomy")
    def catalog():
        return {
            "mode": "demo",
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
