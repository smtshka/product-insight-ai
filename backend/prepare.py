from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.engine import Engine

from backend.app.catalog import ROOT, Taxonomy, read_taxonomy
from backend.app.database import make_engine


def prepare(engine: Engine, taxonomy: Taxonomy) -> None:
    config = Config(str(ROOT / "backend" / "alembic.ini"))
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, "head")
        conn.execute(
            text("INSERT INTO taxonomies (version, checksum, content_json) "
                 "VALUES (:version, :checksum, :content) ON CONFLICT (version) DO NOTHING"),
            {"version": taxonomy.version, "checksum": taxonomy.checksum(),
             "content": Jsonb(taxonomy.model_dump())},
        )
        saved = conn.execute(
            text("SELECT checksum, content_json FROM taxonomies WHERE version = :version"),
            {"version": taxonomy.version},
        ).one()
        if saved.checksum != taxonomy.checksum() or saved.content_json != taxonomy.model_dump():
            raise RuntimeError("taxonomy_version_conflict")


if __name__ == "__main__":
    db = make_engine()
    try:
        prepare(db, read_taxonomy())
        print("schema_ready")
    finally:
        db.dispose()
