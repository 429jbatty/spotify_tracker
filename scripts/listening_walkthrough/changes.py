"""Compare captured SQLite rows using their real mapped primary keys."""

from copy import deepcopy
import json

from sqlalchemy import select


def snapshot_tables(session, models):
    """Read detached row values, including writes pending in this transaction.

    Args:
        session: The application's current database session.
        models: Mapped models whose table changes the review displays.
    """
    session.flush()
    return deepcopy({model.__table__.name: [dict(row) for row in
                     session.execute(select(model.__table__)).mappings()] for model in models})


def row_changes(before, after, models):
    """Return inserted/deleted rows and changed columns keyed by actual primary keys.

    Args:
        before: Table snapshots before the operation.
        after: Table snapshots after the operation.
        models: Mapped models supplying primary key definitions.
    """
    changes = {}
    for model in models:
        table = model.__table__
        keys = [column.name for column in table.primary_key.columns]
        index = lambda rows: {tuple(row[key] for key in keys): row for row in rows}
        old, new = index(before[table.name]), index(after[table.name])
        inserted = [row for key, row in new.items() if key not in old]
        deleted = [row for key, row in old.items() if key not in new]
        updated = []
        for key, row in new.items():
            if key not in old:
                continue
            fields = {name: {'before': old[key][name], 'after': value}
                      for name, value in row.items()
                      if json.dumps(old[key][name], sort_keys=True, default=str) !=
                      json.dumps(value, sort_keys=True, default=str)}
            if fields:
                updated.append({'key': {name: row[name] for name in keys}, 'changes': fields})
        operations = {name: rows for name, rows in
                      [('inserted', inserted), ('updated', updated), ('deleted', deleted)] if rows}
        if operations:
            changes[table.name] = operations
    return changes
