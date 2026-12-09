"""Bounded timing aggregates, independent of provider and database implementations."""
from contextlib import contextmanager
import time
import uuid
from contextvars import ContextVar

from .operations import count, current_operation, emit, record, _STAGE


_REMOTE = ContextVar("albumary_remote_operation", default=None)

def elapsed_ms(started):
    return round((time.perf_counter() - started) * 1000, 3)


@contextmanager
def stage(name, *, detail=False):
    op = current_operation()
    if op is None or not op.enabled:
        yield
        return
    token = _STAGE.set(name)
    started = time.perf_counter()
    stage_id = uuid.uuid4().hex if op is not None and detail else None
    if stage_id:
        emit("operation_stage_started", stage=name, stage_id=stage_id)
    outcome = "succeeded"
    try:
        yield
    except BaseException:
        outcome = "failed"
        if op is not None and not op.fields.get("failed_stage"):
            op.set(failed_stage=name)
        raise
    finally:
        if op is not None:
            duration = elapsed_ms(started)
            record("stage", {"stage": name}, count=1, total_duration_ms=duration,
                   max_duration_ms=duration, failed_count=int(outcome == "failed"))
            if stage_id:
                emit("operation_stage_finished", stage=name, stage_id=stage_id, outcome=outcome,
                     duration_ms=duration)
        _STAGE.reset(token)


@contextmanager
def provider_call(provider, name, *, attempts_observable=False):
    """A logical remote operation; only explicit attempts count as HTTP attempts."""
    op = current_operation()
    if op is None or not op.enabled:
        yield
        return
    started = time.perf_counter()
    remote_token = _REMOTE.set((provider, name, attempts_observable))
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        duration = elapsed_ms(started)
        count("provider_call_count")
        count("provider_duration_ms", duration)
        record("provider", {"remote_provider": provider, "remote_operation": name,
                             "attempts_observable": attempts_observable},
               call_count=1, duration_ms=duration, failed_call_count=int(failed))
        _REMOTE.reset(remote_token)


def record_provider_attempt(provider, name, *, status_code=None, timeout=False, failed=False):
    fields = {"observed_attempt_count": 1, "rate_limited_count": int(status_code == 429),
              "timeout_count": int(timeout), "failed_attempt_count": int(failed)}
    record("provider", {"remote_provider": provider, "remote_operation": name,
                        "attempts_observable": True}, **fields)


@contextmanager
def wait(provider, name, kind):
    op = current_operation()
    if op is None or not op.enabled:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        duration = elapsed_ms(started)
        count("provider_wait_ms", duration)
        active = _REMOTE.get()
        observable = active[2] if active is not None and active[:2] == (provider, name) else False
        record("provider", {"remote_provider": provider, "remote_operation": name,
                            "attempts_observable": observable}, **{f"{kind}_wait_ms": duration})


def cache_lookup(name, outcome):
    record("cache", {"cache_name": name, "cache_outcome": outcome}, lookup_count=1)


def measured(name, *, detail=False):
    """Stage decorator for existing synchronous boundaries."""
    from functools import wraps
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with stage(name, detail=detail):
                return func(*args, **kwargs)
        return wrapped
    return decorate


def remote(provider, name, *, attempts_observable=False):
    """Instrument one known client boundary, without inspecting arguments."""
    from functools import wraps
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with provider_call(provider, name, attempts_observable=attempts_observable):
                return func(*args, **kwargs)
        return wrapped
    return decorate
