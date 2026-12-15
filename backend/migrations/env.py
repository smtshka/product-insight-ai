from alembic import context

from backend.app.database import make_engine


def apply(connection):
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


connection = context.config.attributes.get("connection")
if connection is not None:
    apply(connection)
else:
    engine = make_engine()
    try:
        with engine.connect() as connection:
            apply(connection)
    finally:
        engine.dispose()
