"""Pure transitions for a ListenBrainz connection's saved polling state."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING

from backend.app.schemas import ListenBrainzCheckError
from backend.app.services.listening.plays import SECOND_US

if TYPE_CHECKING:
    from backend.app.services.tracking.listenbrainz_pages import HistoryPrefix


OVERLAP_SECONDS = 72 * 60 * 60
TRANSIENT_RETRY_US = 60 * SECOND_US


@dataclass(frozen=True, slots=True)
class ListenBrainzCheckpoint:
    """Acquisition coverage and the latest safe status, stored on the existing source."""

    active_from_s: int
    covered_through_s: int
    overlap_through_s: int | None = None
    overlap_first: bool = False
    last_attempt_us: int | None = None
    last_success_us: int | None = None
    counts: dict[str, int] = field(default_factory=dict)
    last_error: ListenBrainzCheckError | None = None
    retry_at_us: int | None = None
    catch_up_remaining: bool = False

    @classmethod
    def activated_at(cls, now_us: int) -> ListenBrainzCheckpoint:
        active_from_s = (now_us + SECOND_US - 1) // SECOND_US
        return cls(active_from_s=active_from_s, covered_through_s=active_from_s - 1)

    def overlap_bounds(self, upper_s: int) -> tuple[int, int]:
        """Return the exclusive start and inclusive end of the overlap scan."""
        end = min(self.covered_through_s, upper_s)
        floor = max(self.active_from_s - 1, end - OVERLAP_SECONDS)
        return max(floor, self.overlap_through_s or floor), end

    def poll_block(self, now_us: int) -> tuple[ListenBrainzCheckError | None, int | None] | None:
        """Return the current blocking error and optional retry second."""
        if self.last_error == "account_not_found":
            return self.last_error, None
        if self.retry_at_us is not None and self.retry_at_us > now_us:
            code = "rate_limited" if self.last_error == "incomplete_history" else self.last_error
            return code, self.retry_at_us // SECOND_US
        return None

    def after_acquisition(
        self, *, forward: HistoryPrefix, overlap: HistoryPrefix, started_us: int, finished_us: int,
    ) -> ListenBrainzCheckpoint:
        """Record proved coverage, poll outcome, and priority for a deferred overlap."""
        upper_s = started_us // SECOND_US
        overlap_after, overlap_upper = self.overlap_bounds(upper_s)
        overlap_through = overlap.through_s if overlap.through_s < overlap_upper else None
        deferred_until = forward.deferred_until or overlap.deferred_until
        saturated = forward.saturated or overlap.saturated
        last_error = None
        if saturated:
            last_error = "incomplete_history"
        elif deferred_until is not None:
            last_error = "rate_limited"
        # Give overlap the next first slot when forward used the only available slot.
        return replace(
            self, covered_through_s=forward.through_s, overlap_through_s=overlap_through,
            overlap_first=overlap_after < overlap_upper and bool(forward.pages_read) and not overlap.pages_read,
            last_attempt_us=started_us, last_success_us=self.last_success_us if saturated else finished_us,
            catch_up_remaining=forward.through_s < upper_s or overlap_through is not None,
            last_error=last_error, retry_at_us=deferred_until * SECOND_US if deferred_until is not None else None,
        )

    def after_failure(
        self, *, code: ListenBrainzCheckError, retry_at_s: int | None, started_us: int, failed_us: int,
    ) -> ListenBrainzCheckpoint:
        """Record a failed attempt and its retry policy without advancing coverage."""
        retry_at_us = None
        if retry_at_s is not None:
            retry_at_us = retry_at_s * SECOND_US
        elif code != "account_not_found":
            retry_at_us = failed_us + TRANSIENT_RETRY_US
        return replace(
            self, last_attempt_us=started_us, last_error=code, retry_at_us=retry_at_us, catch_up_remaining=True,
        )

    def after_reverification(self) -> ListenBrainzCheckpoint:
        """Clear a missing-account block while preserving coverage and other cooldowns."""
        if self.last_error == "account_not_found":
            return replace(self, last_error=None, retry_at_us=None)
        return self

    def stored(self):
        return asdict(self)
