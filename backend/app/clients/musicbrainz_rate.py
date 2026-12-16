"""One MusicBrainz request at a time across processes on the same host."""

import fcntl
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path

from backend.app.config import get_settings
from backend.app.observability import wait

MIN_REQUEST_INTERVAL = 1.1
MAX_WAIT_SECONDS = 5


def retry_after(value):
    """Parse delta seconds or an HTTP date, with a short fallback for a missing header."""
    now = time.time()
    if isinstance(value, str):
        try:
            seconds = float(value)
            if isfinite(seconds) and seconds >= 0:
                return now + seconds
        except ValueError:
            try:
                return parsedate_to_datetime(value).timestamp()
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    return now + 60


@contextmanager
def request_slot(provider, operation):
    """Serialize dispatch through response, bounding other callers' wait for a turn."""
    directory = Path(get_settings().data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".musicbrainz-rate").open("a+") as handle:
        deadline = time.monotonic() + MAX_WAIT_SECONDS
        with wait(provider, operation, "pacing"):
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("MusicBrainz busy") from None
                    time.sleep(0.05)
            handle.seek(0)
            ready_at = float(handle.read(64) or 0)
            if not isfinite(ready_at) or ready_at < 0:
                raise ValueError("Invalid MusicBrainz pacing state")
            delay = ready_at - time.time()
            if delay > deadline - time.monotonic():
                raise TimeoutError("MusicBrainz cooling down")
            if delay > 0:
                time.sleep(delay)

        def persist(timestamp):
            handle.seek(0)
            handle.truncate()
            handle.write(str(timestamp))
            handle.flush()

        def defer(header):
            nonlocal ready_at
            ready_at = retry_after(header)

        # Reserve before dispatch in case the process exits during I/O. Keep a
        # full gap after completion even if dispatch was delayed by the OS.
        persist(time.time() + MIN_REQUEST_INTERVAL)
        try:
            yield defer
        finally:
            persist(max(ready_at, time.time() + MIN_REQUEST_INTERVAL))
