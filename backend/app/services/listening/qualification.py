"""Qualify a single ordered tracklist without resolving metadata or publishing."""

from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from backend.app.listening_rules import WINDOW_US, can_start, qualifies


@dataclass(frozen=True)
class Credit:
    event_id: int
    time_us: int
    slot: tuple[int, int]
    method: str | None = None


@dataclass(frozen=True)
class QualifiedPrefix:
    start_us: int
    crossing_us: int
    event_ids: tuple[int, ...]


class RollingWindow:
    """Keep all in-range plays, counting each position once."""

    def __init__(self, first, previous_end=None, previous_crossing=None):
        self.first = first
        self.previous_end = previous_end
        self.previous_crossing = previous_crossing
        self.plays = deque()
        self.counts = Counter()

    def _advance(self, time_us):
        """Drop expired plays and recheck restart eligibility if the opener expired."""
        while self.plays:
            play = self.plays[0]
            if (play.time_us >= time_us - WINDOW_US and
                    can_start(play.time_us, play.slot, self.first, self.previous_end, self.previous_crossing)):
                break
            self.plays.popleft()
            self.counts[play.slot] -= 1
            if not self.counts[play.slot]:
                del self.counts[play.slot]

    def add(self, credit):
        self.plays.append(credit)
        self.counts[credit.slot] += 1
        self._advance(credit.time_us)

    def distinct(self, *, latest=False):
        """Seal earliest surviving evidence, but retain refreshes for live progress."""
        selected = {}
        for play in reversed(self.plays) if latest else self.plays:
            selected.setdefault(play.slot, play)
        return selected.values()


def qualify(credits: Iterable[Credit], *, total: int, first: tuple[int, int],
            sealed: Iterable[tuple[int, int]] = ()) -> Iterator[QualifiedPrefix]:
    """Consume one profile and edition in playback time and replay-key order.

    Sealed (start, crossing) pairs reset progress before consuming the
    next credit. An ineligible tail cannot consume the next valid opener.
    """
    window = RollingWindow(first)
    boundaries = iter(sorted(sealed))
    boundary = next(boundaries, None)
    for credit in credits:
        while boundary and boundary[0] <= credit.time_us:
            window = RollingWindow(first, boundary[0] + WINDOW_US, boundary[1])
            boundary = next(boundaries, None)
        window.add(credit)
        if qualifies(len(window.counts), total):
            start = window.plays[0].time_us
            yield QualifiedPrefix(start, credit.time_us, tuple(play.event_id for play in window.distinct()))
            window = RollingWindow(first, start + WINDOW_US, credit.time_us)
