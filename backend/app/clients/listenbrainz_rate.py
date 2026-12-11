"""Coordinate ListenBrainz request starts and cooldown across API and worker processes."""

import fcntl
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from math import ceil, isfinite
from pathlib import Path
from time import monotonic, sleep, time

from backend.app.config import get_settings
from backend.app.observability import wait

MAX_PACING_WAIT = 2.0
MIN_REQUEST_INTERVAL = 1.0
DEFAULT_RATE_COOLDOWN = 60
# Ignore impossible clock values while allowing realistic upstream cooldowns.
LAST_SUPPORTED_EPOCH = 253402300799


class ListenBrainzRateLimited(Exception):
    """A shared request slot is unavailable within this call's wait budget."""

    def __init__(self, retry_at):
        super().__init__("ListenBrainz requests are temporarily rate limited.")
        self.retry_at = ceil(retry_at)


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) and 0 <= result <= LAST_SUPPORTED_EPOCH else None


def response_cooldown(headers, status, now):
    """Read the longest indicated cooldown for an exhausted upstream quota."""
    if status != 429 and _number(headers.get("X-RateLimit-Remaining")) != 0:
        return None
    reset_in = _number(headers.get("X-RateLimit-Reset-In"))
    reset_at = _number(headers.get("X-RateLimit-Reset"))
    retry = headers.get("Retry-After")
    retry_in = _number(retry)
    if retry is not None and retry_in is None:
        try:
            retry_in = max(0, parsedate_to_datetime(retry).timestamp() - now)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    reset = reset_in if reset_in is not None else max(0, reset_at - now) if reset_at is not None else None
    delays = [delay for delay in (reset, retry_in) if delay is not None]
    delay = max(delays, default=DEFAULT_RATE_COOLDOWN)
    return min(LAST_SUPPORTED_EPOCH, now + max(MIN_REQUEST_INTERVAL, delay))


@contextmanager
def request_slot(remote_operation, deadline):
    """Yield a cooldown writer while retaining the shared lock through the response."""
    directory = Path(get_settings().data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    # Retain the inode across attempts so a waiting process always locks the same file.
    with (directory / ".listenbrainz-rate").open("a+") as handle:
        wait_until = min(deadline, monotonic() + MAX_PACING_WAIT)
        with wait("listenbrainz", remote_operation, "pacing"):
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = wait_until - monotonic()
                    if remaining <= 0:
                        raise ListenBrainzRateLimited(time() + MAX_PACING_WAIT) from None
                    sleep(min(0.05, remaining))
            handle.seek(0)
            ready_at = _number(handle.read(64)) or 0
            delay = max(0, ready_at - time())
            if delay > 0 and delay >= wait_until - monotonic():
                raise ListenBrainzRateLimited(ready_at)
            if delay:
                sleep(delay)

        def defer_until(retry_at):
            handle.seek(0)
            handle.truncate()
            handle.write(str(retry_at))
            handle.flush()

        defer_until(time() + MIN_REQUEST_INTERVAL)
        yield defer_until
