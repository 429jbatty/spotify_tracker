"""Acquire bounded, completely read prefixes of ListenBrainz history."""

from dataclasses import dataclass
from time import monotonic

from backend.app.clients import listenbrainz
from backend.app.observability import count
from backend.app.services.listening.adapters.listenbrainz import history_second

MAX_PAGES = 4
POLL_BUDGET_SECONDS = 16
OVERLAP_SECONDS = 72 * 60 * 60


@dataclass(slots=True)
class HistoryPrefix:
    """Rows through an inclusive, proved-complete second."""

    through_s: int
    rows: list
    pages_read: int = 0
    saturated: bool = False
    deferred_until: int | None = None


def read_prefix(username, *, after_s, upper_s, pages, deadline):
    """Read the earliest pages and leave any potentially split last second unread."""
    prefix = HistoryPrefix(after_s, [])
    for _ in range(pages):
        if prefix.through_s >= upper_s or monotonic() + 2 >= deadline:
            break
        try:
            rows = listenbrainz.fetch_history(username, min_ts=prefix.through_s, deadline=deadline)
        except listenbrainz.ListenBrainzError as exc:
            if not exc.local_deferral:
                raise
            prefix.deferred_until = exc.retry_at
            break
        prefix.pages_read += 1
        count("source_rows_seen", len(rows))
        timed = [(history_second(row), row) for row in rows]
        seconds = [second for second, _ in timed if second is not None]
        if seconds != sorted(seconds, reverse=True) or any(second <= prefix.through_s for second in seconds):
            raise listenbrainz.ListenBrainzError("invalid_response")

        full = len(rows) == listenbrainz.HISTORY_PAGE_LIMIT
        if full and len(seconds) != len(rows):
            # Unplaced rows on a full page prevent proving where the page stopped.
            prefix.rows.extend(row for second, row in timed if second is None)
            prefix.saturated = True
            break
        if full and seconds[0] <= upper_s:
            # The next call's exclusive min_ts replays this entire second.
            through_s = seconds[0] - 1
        else:
            # A short page exhausts the history. A newer row on a full forward
            # page proves every second at or below the fixed upper bound was read.
            through_s = upper_s
        prefix.rows.extend(row for second, row in reversed(timed) if second is None or second <= through_s)
        prefix.through_s = through_s
        if full and seconds[0] == seconds[-1] and seconds[0] <= upper_s:
            prefix.saturated = True
            break
    return prefix
