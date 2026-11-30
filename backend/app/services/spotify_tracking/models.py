"""Values and expected errors for a live Spotify tracking run."""

from dataclasses import dataclass
from typing import Any

from backend.app.database.repositories.spotify_tracking_records import TrackingCompletion, TrackingMembership


@dataclass(frozen=True, slots=True)
class ScheduledTrackingTarget:
    user_slug: str


@dataclass(frozen=True)
class CompletionIntent:
    """One completed Spotify album with the evidence needed to resolve it."""

    completion: TrackingCompletion
    metadata: dict[str, Any] | None
    repeat_hint: TrackingMembership | None
    can_fill_metadata: bool


@dataclass(frozen=True)
class PreparedTracking:
    """Proposed cursor, remaining partials, and listens from the provider phase."""

    tracks_fetched: int
    completions: list[CompletionIntent]
    cursor: str | None
    partials: dict[str, Any]


class TrackingConflict(Exception):
    """The checkpoint was rejected because its captured state was stale."""

    def __init__(self):
        super().__init__("Spotify sync state changed. Please try again.")


class TrackingProfileNotFound(KeyError):
    """The requested profile does not exist."""


class TrackingDisconnected(LookupError):
    """The profile does not have usable Spotify credentials."""


class TrackingFailed(RuntimeError):
    """An unexpected tracking failure with an application-controlled message."""

    def __init__(self):
        super().__init__("Spotify sync failed. Please try again.")
