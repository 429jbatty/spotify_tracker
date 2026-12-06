"""Detached targets and outcomes for ongoing poll jobs."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol, TypedDict

from sqlalchemy.orm import Session


OpenSession = Callable[[], AbstractContextManager[Session]]


@dataclass(frozen=True, slots=True)
class ScheduledPollTarget:
    """Exact connection selected by the scheduler before provider work."""

    user_id: int
    source_id: int
    provider: str
    transport: str
    incarnation: str
    generation: int


class PollCounts(TypedDict):
    """Committed acquisition outcome for one connection."""

    tracks_fetched: int
    accepted_plays: int
    duplicate_plays: int
    pending_batch_count: int


@dataclass(frozen=True, slots=True)
class PollAcquisition:
    """Committed poll counts and current event IDs for the common matcher."""

    counts: PollCounts
    event_ids: frozenset[int]


class PollHandler(Protocol):
    """One ongoing provider poll for a selected connection."""

    def poll(self, target: ScheduledPollTarget) -> PollAcquisition:
        """Acquire one provider page.

        Args:
            target: Exact connected source selected for this scheduled run.

        Returns:
            Counts and current events from the committed poll.
        """


@dataclass(frozen=True, slots=True)
class PollOutcome:
    """One source's result, including a sanitized failure category when applicable."""

    user_id: int
    source_id: int
    provider: str
    counts: PollCounts | None = None
    failure: str | None = None
