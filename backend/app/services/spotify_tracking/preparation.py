"""Fetch and enrich the supplied inputs for a live Spotify checkpoint."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from dateutil.parser import isoparse
from structlog.contextvars import bind_contextvars

from backend.app.album_completion import ALBUM_COMPLETION_THRESHOLD
from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.clients.spotify_user import SpotifyUserClient
from backend.app.database.repositories.album_records import album_display_key
from backend.app.database.repositories.spotify_tracking_records import TrackingSnapshot
from backend.app.services.metadata import entrypoints as metadata_lookup
from backend.app.services.spotify_tracking.completion import active_partials, calculate_progress
from backend.app.services.spotify_tracking.models import CompletionIntent, PreparedTracking


def prepare_tracking(snapshot: TrackingSnapshot, spotify: SpotifyUserClient) -> PreparedTracking:
    """Fetch plays, calculate detached progress, and enrich completion candidates."""
    cursor, saved_partials, baseline = _starting_progress(snapshot)
    if baseline:
        started_at = datetime.now(timezone.utc).isoformat()

    bind_contextvars(sync_phase="fetch_recent_tracks")
    tracks = spotify.fetch_recent_tracks(cursor)
    if baseline:
        # This page establishes a cutoff without inventing past listens.
        cursor = max((track["played_at"] for track in tracks), key=isoparse, default=started_at)
        return PreparedTracking(len(tracks), [], cursor, {})

    bind_contextvars(sync_phase="derive_listens")
    active = active_partials(saved_partials, now=datetime.now(timezone.utc))
    ordered = sorted(tracks, key=lambda play: isoparse(play["played_at"]))
    if ordered:
        cursor = ordered[-1]["played_at"]

    facts = {}
    for play in ordered:
        album_id = play["album_id"]
        if album_id not in active and album_id not in facts:
            facts[album_id] = spotify.fetch_album_facts(album_id)
    partials, completed = calculate_progress(active, ordered, facts, threshold=ALBUM_COMPLETION_THRESHOLD)

    completions = []
    metadata_by_title = {}
    deferred = snapshot.deferred_completions if snapshot.account.is_recorded else ()
    # A Spotify album can complete again on a later page. Deduplicate by ID and
    # timestamp so its new completion can coexist with earlier deferred listens.
    candidates = {(item.spotify_album_id, item.listened_at): item for item in deferred}
    for item in completed:
        candidates.setdefault((item.spotify_album_id, item.listened_at), item)
    for completion in candidates.values():
        artist, title = completion.artist, completion.title
        # The write phase verifies that the membership and identity survived the fetch.
        hint = snapshot.memberships.get(album_display_key(artist, title))
        if hint and (
            completion.musicbrainz_identity or not hint.can_skip_enrichment
            or hint.normalized_identity != normalized_artist_title_identity(artist, title)
        ):
            hint = None
        key = (artist, title)
        if hint is None and key not in metadata_by_title:
            metadata_by_title[key] = metadata_lookup.get_album_metadata(artist, title)
        metadata = metadata_by_title.get(key) if hint is None else None
        confidence = metadata_lookup.metadata_match_confidence(metadata)
        if confidence < metadata_lookup.CANONICAL_AUTO_APPLY_CONFIDENCE:
            metadata = None
        release_group = release_group_identity(metadata.get("release_group_mbid")) if metadata else None
        saved_identity = completion.musicbrainz_identity
        can_fill_metadata = False
        if saved_identity and release_group is None:
            # A weak result or lookup miss cannot erase a previously identified release.
            metadata = saved_identity
        elif release_group:
            completion = replace(completion, musicbrainz_identity={
                "release_group_mbid": release_group,
                "artist": metadata.get("artist") or artist,
                "name": metadata.get("name") or title,
            })
            can_fill_metadata = bool(metadata.get("artist") and metadata.get("name"))
        completions.append(CompletionIntent(completion, metadata, hint, can_fill_metadata))

    return PreparedTracking(len(tracks), completions, cursor, partials)


def _starting_progress(snapshot: TrackingSnapshot) -> tuple[str | None, dict[str, Any], bool]:
    if snapshot.account.is_recorded:
        return snapshot.cursor, snapshot.partials, False

    # A valid legacy cursor prevents replay, but unattributed partials cannot
    # be combined with plays from the current Spotify account.
    cursor = snapshot.cursor
    if cursor:
        try:
            if isoparse(cursor).utcoffset() is not None:
                return cursor, {}, False
        except ValueError:
            pass
    return None, {}, True
