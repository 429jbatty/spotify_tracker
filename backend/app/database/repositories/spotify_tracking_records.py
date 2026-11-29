"""Detached rows used by the Spotify tracking workflow."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TrackingGuard:
    """Profile, connection, and version facts used to recheck a run."""

    user_id: int
    profile_uuid: str
    user_slug: str
    owner_account_id: int | None
    is_active: bool
    spotify_sync_enabled: bool
    has_credentials: bool
    spotify_user_id: str | None
    generation: str | None


@dataclass(frozen=True)
class CheckpointAccount:
    """Distinguish legacy progress from progress tied to a connection with no account ID."""

    is_recorded: bool
    spotify_user_id: str | None


@dataclass(frozen=True)
class TrackingMembership:
    """Catalog identity held by the profile when provider work began."""

    album_id: int
    normalized_identity: str
    release_group: str | None
    can_skip_enrichment: bool


@dataclass(frozen=True)
class TrackingCompletion:
    """Spotify evidence for an album that already reached the listen threshold."""

    spotify_album_id: str
    artist: str
    title: str
    listened_at: str
    musicbrainz_identity: dict[str, str] | None = None


@dataclass(frozen=True)
class TrackingSnapshot:
    """Progress and membership identities copied from one read transaction."""

    guard: TrackingGuard
    refresh_token: str | None = field(repr=False)
    account: CheckpointAccount
    cursor: str | None
    partials: dict[str, Any]
    memberships: dict[str, TrackingMembership]
    deferred_completions: tuple[TrackingCompletion, ...]


@dataclass(frozen=True)
class StagedListen:
    """Report catalog and membership additions for credit projection and sync counts."""

    album_id: int
    catalog_added: bool
    membership_added: bool


class TrackingIdentityConflict(Exception):
    """A captured membership or identity changed during provider work."""


class TrackingCatalogAmbiguity(Exception):
    """A completion has no safe match in the current catalog."""
