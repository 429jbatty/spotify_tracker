"""One local SQLite write unit; remote work happens before entering it."""

from contextlib import contextmanager


@contextmanager
def listening_write(session):
    """Own one SQLite write unit for listening persistence.

    Acquire BEGIN IMMEDIATE before reading mutable state, commit on normal exit,
    and roll back on failure. Do network work before entering this context.

    Args:
        session: Fresh caller-owned SQLAlchemy session with no active transaction.

    Yields:
        None while the session holds the write lock and mutation marker.

    Raises:
        RuntimeError: The session already has a transaction.
    """
    if session.in_transaction():
        raise RuntimeError("Start a fresh unit of work before taking the listening write lock")
    with session.begin():
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.info["listening_write"] = True
        try:
            yield
            session.flush()
        finally:
            session.info.pop("listening_write", None)


def require_write(session):
    """Require the session to be inside listening_write before mutating rows.

    Args:
        session: SQLAlchemy session about to perform a listening mutation.

    Raises:
        RuntimeError: The write marker or active transaction is missing.
    """
    if not session.info.get("listening_write") or not session.in_transaction():
        raise RuntimeError("Listening mutation requires listening_write()")
