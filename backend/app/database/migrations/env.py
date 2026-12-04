from alembic import context
from alembic.util import CommandError
from sqlalchemy import Connection

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import migration_connection
from backend.app.database.models import Base


def target_metadata():
    opted_in = context.config.attributes.get("allow_listening_schema", False)
    opted_in = opted_in or context.get_x_argument(as_dictionary=True).get("listening_schema") == "1"
    if opted_in:
        from backend.app.database.models.listening import ListeningBase
        return ListeningBase.metadata
    return Base.metadata


def run_migrations(connection: Connection) -> None:
    # A SQLite batch rebuild drops the original table. Suspend FK enforcement
    # on this migration connection, then validate all references before commit.
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.commit()
    try:
        _run_transactional_migrations(connection)
    finally:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.commit()


def _run_transactional_migrations(connection: Connection) -> None:
    # sqlite3's legacy transaction mode does not BEGIN for DDL. Put the
    # schema changes and Alembic's revision updates in the same transaction.
    with connection.begin():
        connection.exec_driver_sql("BEGIN")
        context.configure(
            connection=connection,
            target_metadata=target_metadata(),
            render_as_batch=True,
            transactional_ddl=True,
        )
        with context.begin_transaction():
            context.run_migrations()
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise CommandError("SQLite foreign-key integrity check failed during migration.")


if context.is_offline_mode():
    raise CommandError("Albumary migrations require a live SQLite connection.")

connection = context.config.attributes.get("connection")
if connection is not None:
    run_migrations(connection)
else:
    engine = get_engine()
    try:
        with migration_connection(engine) as connection:
            run_migrations(connection)
    finally:
        engine.dispose()
