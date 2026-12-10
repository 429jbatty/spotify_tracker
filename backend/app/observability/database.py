"""Database execution and committed effects, without changing transaction ownership."""
from collections import Counter
import time

from sqlalchemy import event

from .operations import current_operation, count, record, set_fields, emit, _STAGE
from .measurements import elapsed_ms

_PENDING = "observability_pending_effects"
_SUMMARIES = "observability_pending_summaries"


def stage_effects(session, **counts):
    """Buffer facts in the existing listening write; its owner confirms commit."""
    if current_operation() is not None and session.info.get("listening_write"):
        session.info.setdefault(_PENDING, Counter()).update(counts)


def stage_summary(session, family, dimensions, **values):
    if current_operation() is not None and session.info.get("listening_write"):
        pending = session.info.setdefault(_SUMMARIES, {})
        key = family, tuple(dimensions.items())
        if key in pending or len(pending) < 64:
            pending.setdefault(key, Counter()).update(values)


def discard_effects(session):
    session.info.pop(_PENDING, None)
    session.info.pop(_SUMMARIES, None)


def commit_effects(session):
    pending = session.info.pop(_PENDING, {})
    for key, value in pending.items():
        count(key, value)
    for (family, dims), values in session.info.pop(_SUMMARIES, {}).items():
        record(family, dict(dims), **dict(values))
    if pending.get("committed_batch_count"):
        set_fields(checkpoint_committed=True, checkpoint_commit_state="committed")
        op = current_operation()
        now = time.perf_counter()
        if op is not None and now - op.last_progress >= 10:
            op.last_progress = now
            emit("operation_progress", checkpoint_committed=True, **dict(op.counters))


def install_engine_measurements(engine):
    """Attach once per newly owned engine. Store timing on execution contexts."""
    @event.listens_for(engine, "before_cursor_execute")
    def before(_connection, _cursor, statement, _parameters, context, _many):
        try:
            op = current_operation()
            if op is not None and op.enabled:
                category = statement.lstrip().split(None, 1)[0].lower() if statement.strip() else "other"
                if category in ("begin", "commit", "rollback", "savepoint", "release"):
                    category = "transaction"
                if category not in ("select", "insert", "update", "delete", "transaction"):
                    category = "other"
                context._albumary_measurement = (op, category, time.perf_counter(), _STAGE.get())
        except Exception:
            pass

    def finish(context, failed=False):
        try:
            measurement = getattr(context, "_albumary_measurement", None)
            if measurement is None:
                return
            del context._albumary_measurement
            op, category, started, stage_name = measurement
            duration = elapsed_ms(started)
            # Attribute to the operation that issued the statement, not later context.
            op.add("db_statement_count")
            op.add("db_duration_ms", duration)
            dimensions = {"statement_category": category}
            if stage_name is not None:
                dimensions["stage"] = stage_name
            op.summary("database", dimensions, statement_count=1,
                       duration_ms=duration, failed_statement_count=int(failed))
        except Exception:
            pass

    @event.listens_for(engine, "after_cursor_execute")
    def after(_connection, _cursor, _statement, _parameters, context, _many):
        finish(context)

    @event.listens_for(engine, "handle_error")
    def error(exception_context):
        finish(exception_context.execution_context, failed=True)
