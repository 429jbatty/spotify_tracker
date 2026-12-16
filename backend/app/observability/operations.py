"""Attempt identities and bounded summaries; never participate in persistence."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import re
import os
import time
import uuid

import structlog
from structlog.contextvars import bound_contextvars, bind_contextvars

_ACTIVE = ContextVar("albumary_operation", default=None)
_STAGE = ContextVar("albumary_stage", default=None)
_MUTED = ContextVar("albumary_telemetry_write_depth", default=0)
_IDENTITY = ("operation_id", "operation_type", "trigger", "caused_by_operation_id", "user_id",
             "source_id", "source_kind", "source_provider", "source_transport", "import_session_id",
             "album_id", "scope")
_NAME = re.compile(r"^[a-z][a-z0-9_.]{0,79}$")
MAX_DIMENSIONS = 64


def _name(value):
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _scalar(value):
    return value is None or type(value) in (bool, int, float) or isinstance(value, str) and len(value) <= 160


def emit(event, **fields):
    """Bound fields and swallow telemetry failures, never business failures."""
    try:
        fields = {key: value for key, value in fields.items() if _name(key) and _scalar(value)}
        op = current_operation()
        if op is not None and not op.enabled:
            return
        if _MUTED.get() and op is not None:
            if len(op.buffer) < MAX_DIMENSIONS:
                op.buffer.append((event, fields))
            else:
                op.fields["detail_truncated"] = True
            return
        structlog.get_logger("albumary.operations").info(event, observability_schema_version=1, **fields)
    except Exception:
        pass


@dataclass
class Operation:
    operation_id: str
    operation_type: str
    fields: dict = field(default_factory=dict)
    counters: Counter = field(default_factory=Counter)
    summaries: dict = field(default_factory=dict)
    buffer: list = field(default_factory=list)
    outcome: str = "succeeded"
    enabled: bool = True
    last_progress: float = 0.0

    def set(self, **fields):
        try:
            for key, value in fields.items():
                if _name(key) and _scalar(value) and (key in self.fields or len(self.fields) < MAX_DIMENSIONS):
                    self.fields[key] = value
            bind_contextvars(**{k: v for k, v in fields.items() if k in _IDENTITY})
        except Exception:
            pass

    def add(self, name, value=1):
        if not self.enabled:
            return
        try:
            if _name(name) and type(value) in (int, float):
                if name in self.counters or len(self.counters) < MAX_DIMENSIONS:
                    self.counters[name] += value
                else:
                    self.fields["detail_truncated"] = True
        except Exception:
            pass

    def summary(self, family, dimensions, **values):
        if not self.enabled:
            return
        try:
            key = family, tuple(dimensions.items())
            if key not in self.summaries:
                if len(self.summaries) >= MAX_DIMENSIONS:
                    self.fields["detail_truncated"] = True
                    return
                self.summaries[key] = Counter()
            row = self.summaries[key]
            for name, value in values.items():
                if name.startswith("max_"):
                    row[name] = max(row[name], value)
                else:
                    row[name] += value
        except Exception:
            pass


def current_operation():
    return _ACTIVE.get()


def count(name, value=1):
    op = current_operation()
    if op is not None:
        op.add(name, value)


def set_fields(**fields):
    op = current_operation()
    if op is not None:
        op.set(**fields)


def record(family, dimensions, **values):
    op = current_operation()
    if op is not None:
        if family != "stage" and _STAGE.get() is not None:
            dimensions = {**dimensions, "stage": _STAGE.get()}
        op.summary(family, dimensions, **values)


@contextmanager
def defer_emission():
    """Buffer stage diagnostics until the owning write unit releases its lock."""
    token = _MUTED.set(_MUTED.get() + 1)
    try:
        yield
    finally:
        _MUTED.reset(token)
        op = current_operation()
        if not _MUTED.get() and op is not None:
            pending, op.buffer = op.buffer, []
            for event, fields in pending:
                emit(event, **fields)


def logging_enabled():
    """Whether to collect operational telemetry for this process."""
    return os.environ.get("ALBUMARY_OPERATION_LOGGING_ENABLED", "true").lower() not in {"0", "false", "off", "no"}


@contextmanager
def operation(operation_type, *, trigger=None, **fields):
    """One independent attempt; child measurements never inflate parent costs."""
    parent = current_operation()
    op = Operation(uuid.uuid4().hex, operation_type, enabled=logging_enabled())
    identity = {key: None for key in _IDENTITY}
    identity.update(operation_id=op.operation_id, operation_type=operation_type,
                    trigger=trigger or (parent.fields.get("trigger") if parent else None) or "manual",
                    caused_by_operation_id=parent.operation_id if parent else None)
    identity.update(fields)
    op.fields.update(identity)
    started = time.perf_counter()
    token = _ACTIVE.set(op)
    stage_token = _STAGE.set(None)
    with bound_contextvars(**identity):
        emit("operation_started", **op.fields)
        try:
            yield op
        except BaseException as exc:
            if op.outcome == "succeeded":
                op.outcome = "cancelled" if not isinstance(exc, Exception) else "failed"
            if not op.fields.get("error_type"):
                op.set(error_type=type(exc).__name__)
            raise
        finally:
            try:
                elapsed = round((time.perf_counter() - started) * 1000, 3)
                # Inner workflow scopes may already have restored older context.
                # Summaries belong to the operation's final known identity.
                with bound_contextvars(**{key: op.fields.get(key) for key in _IDENTITY}):
                    for (family, dims), values in op.summaries.items():
                        emit(f"operation_{family}_summary", outcome=op.outcome, **dict(dims), **dict(values))
                emit("operation_finished", **{**op.fields, **dict(op.counters),
                     "outcome": op.outcome, "duration_ms": elapsed})
            except Exception:
                pass
            finally:
                _STAGE.reset(stage_token)
                _ACTIVE.reset(token)


def observed(operation_type, *, trigger=None, context=None, reuse=False):
    """Wrap a boundary without changing its public signature or exception behavior."""
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            active = current_operation()
            if reuse and active is not None and active.operation_type == operation_type:
                return func(*args, **kwargs)
            try:
                fields = context(*args, **kwargs) if context else {}
            except Exception:
                fields = {}
            with operation(operation_type, trigger=trigger, **fields):
                return func(*args, **kwargs)
        return wrapped
    return decorate
