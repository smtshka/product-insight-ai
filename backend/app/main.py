import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import Engine

from .catalog import ROOT, demo_examples, read_taxonomy
from .database import is_ready, make_engine


def create_app(engine: Engine | None = None) -> FastAPI:
    if os.getenv("APP_MODE", "demo") != "demo":
        raise RuntimeError("configuration_unavailable")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = engine if engine is not None else make_engine()
        try:
            yield
        finally:
            if engine is None:
                app.state.engine.dispose()

    app = FastAPI(title="Product Insight AI", lifespan=lifespan)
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
