"""Qualify a single ordered tracklist without resolving metadata or publishing."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from backend.app.listening_rules import WINDOW_US, can_start, qualifies


@dataclass(frozen=True)
class Credit:
    event_id: int
    time_us: int
    slot: tuple[int, int]


@dataclass(frozen=True)
class QualifiedPrefix:
    start_us: int
    crossing_us: int
    event_ids: tuple[int, ...]


def qualify(credits: Iterable[Credit], *, total: int, first: tuple[int, int]) -> Iterator[QualifiedPrefix]:
    """Consume one profile and edition in playback time and replay-key order.

    This is a projection from scratch. Existing sealed history is compared
    separately and cannot be rewritten by this calculation.
    """
    previous_end = previous_crossing = start = None
    seen = {}
    for credit in credits:
        time = credit.time_us
        if start is None or time > start + WINDOW_US:
            if not can_start(time, credit.slot, first, previous_end, previous_crossing):
                continue
            seen.clear()
            start = time
        seen.setdefault(credit.slot, credit.event_id)
        if qualifies(len(seen), total):
            yield QualifiedPrefix(start, time, tuple(seen.values()))
            previous_end, previous_crossing = start + WINDOW_US, time
            start = None
