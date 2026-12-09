"""One local SQLite write unit; remote work happens before entering it."""

from contextlib import contextmanager
import time

from backend.app.observability import count, set_fields, current_operation
from backend.app.observability.operations import defer_emission
from backend.app.observability.measurements import elapsed_ms
from backend.app.observability.database import commit_effects, discard_effects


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
    discard_effects(session)
    transaction_exit_started = held_started = transaction_ended = None
    body_completed = False
    with defer_emission():
        try:
            with session.begin():
                checkout_started = time.perf_counter()
                connection = session.connection()
                count("db_checkout_ms", elapsed_ms(checkout_started))
                lock_started = time.perf_counter()
                try:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                finally:
                    count("db_lock_acquisition_ms", elapsed_ms(lock_started))
                held_started = time.perf_counter()
                session.info["listening_write"] = True
                try:
                    yield
                    flush_started = time.perf_counter()
                    try:
                        session.flush()
                    finally:
                        count("db_flush_ms", elapsed_ms(flush_started))
                    body_completed = True
                finally:
                    session.info.pop("listening_write", None)
                    transaction_exit_started = time.perf_counter()
            transaction_ended = time.perf_counter()
        except BaseException:
            transaction_ended = time.perf_counter()
            count("db_failed_transaction_count")
            if body_completed:
                # Commit/after_commit can raise after SQLite already committed.
                # Do not infer rollback, re-query, retry, or erase prior batches.
                set_fields(transaction_commit_state="unknown")
                pending = session.info.get("observability_pending_effects", {})
                if pending.get("committed_batch_count"):
                    op = current_operation()
                    set_fields(checkpoint_commit_state="unknown", checkpoint_committed=(
                        True if op and op.fields.get("checkpoint_committed") is True else None))
            discard_effects(session)
            raise
        else:
            commit_effects(session)
            count("db_committed_transaction_count")
        finally:
            if held_started is not None:
                count("db_transaction_hold_ms", round((transaction_ended - held_started) * 1000, 3))
            if transaction_exit_started is not None:
                count("db_transaction_exit_ms", round((transaction_ended - transaction_exit_started) * 1000, 3))



def require_write(session):
    """Require the session to be inside listening_write before mutating rows.

    Args:
        session: SQLAlchemy session about to perform a listening mutation.

    Raises:
        RuntimeError: The write marker or active transaction is missing.
    """
    if not session.info.get("listening_write") or not session.in_transaction():
        raise RuntimeError("Listening mutation requires listening_write()")
