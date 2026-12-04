"""Explicit offline reconciliation of the reviewed unversioned baseline snapshot."""

import sqlite3

from alembic import command

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import alembic_config


def reconcile(source_path, target_path, archive_path):
    """Create exact 0001, copy known columns, retain extra legacy tables separately.

    This never stamps or edits the source. Unexpected columns, missing required
    facts or failed constraints stop the copy rather than inventing replacements.
    """
    if target_path.exists() or archive_path.exists():
        raise ValueError("Refusing to overwrite a prior reconciliation")
    source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    if source.execute("SELECT 1 FROM sqlite_master WHERE name='alembic_version'").fetchone():
        source.close()
        raise ValueError("Expected the reviewed unversioned input, not a stamped database")
    engine = get_engine("sqlite:///" + str(target_path.resolve()))
    try:
        with engine.connect() as connection:
            config = alembic_config(); config.attributes["connection"] = connection
            command.upgrade(config, "0001")
        target = sqlite3.connect(target_path, uri=True)
        target.execute("ATTACH DATABASE ? AS original", (source_path.resolve().as_uri() + "?mode=ro&immutable=1",))
        target.execute("PRAGMA foreign_keys=OFF")
        names = {r[0] for r in target.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='alembic_version' AND name NOT LIKE 'sqlite_%'")}
        source_names = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if names - source_names or source_names - names - {"app_state"}:
            raise ValueError("Unreviewed legacy table layout")
        archive = sqlite3.connect(archive_path)
        try:
            with target:
                for table in sorted(names):
                    quote = '"' + table.replace('"', '""') + '"'
                    columns = [r[1] for r in target.execute("PRAGMA table_info(" + quote + ")")]
                    old_columns = [r[1] for r in source.execute("PRAGMA table_info(" + quote + ")")]
                    if set(columns) != set(old_columns):
                        raise ValueError("Unreviewed legacy columns in " + table)
                    selected = ["COALESCE(your_tags,'[]')" if table == "user_albums" and col == "your_tags" else '"' + col + '"' for col in columns]
                    cols = ",".join('"' + col + '"' for col in columns)
                    target.execute(f"INSERT INTO main.{quote} ({cols}) SELECT {','.join(selected)} FROM original.{quote}")
                if target.execute("PRAGMA foreign_key_check").fetchall():
                    raise ValueError("Reconciled baseline failed reference checks")
            for table in sorted(source_names - names):
                definition = source.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
                archive.execute(definition)
                data = source.execute('SELECT * FROM "' + table + '"')
                placeholders = ",".join("?" for _ in data.description)
                while batch := data.fetchmany(1000):
                    archive.executemany('INSERT INTO "' + table + '" VALUES (' + placeholders + ')', batch)
            archive.commit()
        finally:
            archive.close(); target.close()
    finally:
        source.close(); engine.dispose()
