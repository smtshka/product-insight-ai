import os
from contextlib import nullcontext

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import URL, create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .catalog import ROOT, Taxonomy

HEAD = ScriptDirectory.from_config(Config(str(ROOT / "backend" / "alembic.ini"))).get_current_head()


def transaction(bind):
    """Join the operator's short admission transaction or open a standalone one."""
    if isinstance(bind, Connection):
        if not bind.in_transaction():
            raise RuntimeError("transaction_required")
        return nullcontext(bind)
    return bind.begin()


def make_engine() -> Engine:
    url = URL.create(
        "postgresql+psycopg",
        username=os.getenv("POSTGRES_USER", "insight"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "insight"),
    )
    return create_engine(
        url, pool_pre_ping=True, pool_timeout=3,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=3000"},
    )


def is_ready(engine: Engine, taxonomy: Taxonomy) -> bool:
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT version_num, checksum FROM alembic_version "
                     "CROSS JOIN taxonomies WHERE version = :version"),
                {"version": taxonomy.version},
            ).one_or_none()
            return row is not None and row == (HEAD, taxonomy.checksum())
    except SQLAlchemyError:
        return False
