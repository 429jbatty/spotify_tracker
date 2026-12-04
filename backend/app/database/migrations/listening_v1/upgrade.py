"""Frozen transactional table replacement, entered only by explicit 0005 opt-in."""

import time

from .copy import copy_cache, copy_catalog, copy_receipts
from .events import convert
from .legacy import collect
from .schema import create_tables, metadata
from .triggers import install

RENAMED = ("album_listens", "user_albums", "albums", "import_session_logs")
RETIRED = ("imported_listening_events", "spotify_streaming_events", "albums_in_progress",
           "album_metadata_cache", "import_sessions")


def upgrade(connection):
    connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    try:
        for table in RENAMED:
            legacy = f"_legacy_{table}_v1"
            connection.exec_driver_sql(f'ALTER TABLE "{table}" RENAME TO "{legacy}"')
            indexes = connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (legacy,)).scalars().all()
            for name in indexes:
                connection.exec_driver_sql('DROP INDEX "' + name.replace('"', '""') + '"')
        ctx = collect(connection, time.time_ns() // 1000)
        create_tables(connection)
        schema = metadata()
        copy_catalog(connection, schema, ctx)
        convert(connection, schema, ctx)
        copy_receipts(connection, schema, ctx)
        copy_cache(connection, schema)
        for table in RETIRED:
            connection.exec_driver_sql(f'DROP TABLE "{table}"')
        for table in RENAMED:
            connection.exec_driver_sql(f'DROP TABLE "_legacy_{table}_v1"')
        install(connection)
    finally:
        connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
