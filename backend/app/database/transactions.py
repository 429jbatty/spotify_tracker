"""Start explicit SQLite transactions without changing the caller's unit of work."""

from sqlalchemy.orm import Session


_WRITE_TRANSACTION = object()


def begin_read(session: Session) -> None:
    """Ensure a SQLite snapshot before reading. Reuse any open transaction."""
    connection = session.connection()
    # SQLAlchemy autobegin alone does not start a database snapshot with
    # sqlite3's legacy transaction control.
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def begin_write(session: Session) -> None:
    """Acquire the SQLite write lock before guarded reads or writes."""
    connection = session.connection()
    transaction = session.get_transaction()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif session.info.get(_WRITE_TRANSACTION) is not transaction:
        # Promote an open deferred transaction without dropping staged or
        # flushed work. This no-op requires the existing user_app_state table.
        # SQLite can reject promotion if another writer changed the snapshot.
        connection.exec_driver_sql("UPDATE user_app_state SET value = value WHERE 0")
    # Reuse the lock only for this transaction. Commit and rollback end it.
    session.info[_WRITE_TRANSACTION] = transaction
