"""Derive completions from detached state and the existing live tracking rules."""

from copy import deepcopy
from datetime import datetime, timezone

from dateutil.parser import isoparse

from structlog.contextvars import bind_contextvars

import album_metadata_service
import tracking
from backend.app.album_completion import ALBUM_COMPLETION_THRESHOLD
from backend.app.album_identity import normalized_artist_title_identity
from backend.app.database.repositories.album_records import album_display_key
from backend.app.database.repositories.spotify_tracking_records import TrackingSnapshot
from backend.app.services.spotify_tracking.models import CompletionIntent, PreparedTracking
from spotify_manager import SpotifyAPI


STALE_HOURS = 48


def prepare_tracking(snapshot: TrackingSnapshot, spotify: SpotifyAPI) -> PreparedTracking:
    """Fetch plays and propose progress and completions for the locked write phase."""
    # An unattributed legacy cursor can prevent replay, but old partials
    # cannot be safely combined with plays from the current account.
    cursor = snapshot.cursor if snapshot.account.is_recorded else _legacy_cursor(snapshot.cursor)
    partials = deepcopy(snapshot.partials) if snapshot.account.is_recorded else {}
    baseline = not snapshot.account.is_recorded and cursor is None
    if baseline:
        # An empty provider page still needs a cutoff for the next run.
        started_at = datetime.now(timezone.utc).isoformat()
    bind_contextvars(sync_phase="fetch_recent_tracks")
    tracks = spotify.fetch_recent_tracks(cursor)
    if tracks:
        cursor = max((track["played_at"] for track in tracks), key=isoparse)
    if baseline:
        # The first page establishes a cutoff without inventing past listens.
        return PreparedTracking(len(tracks), [], cursor or started_at, {})

    bind_contextvars(sync_phase="derive_listens")
    state = {"albums_in_progress": partials}
    tracking.cleanup_stale_albums(state, max_age_hours=STALE_HOURS)
    tracking.update_album_progress(state, spotify, tracks)
    completed_ids = tracking.check_album_completion(state, threshold=ALBUM_COMPLETION_THRESHOLD)

    completions = []
    for album_id in completed_ids:
        partial = partials.pop(album_id)
        artist, title = partial["artist"], partial["album_name"]
        # A unique exact title can save a MusicBrainz lookup. The write phase
        # still checks that the membership and album identity survived the fetch.
        hint = snapshot.memberships.get(album_display_key(artist, title))
        if hint and (not hint.can_skip_enrichment
                     or hint.normalized_identity != normalized_artist_title_identity(artist, title)):
            hint = None
        metadata = None if hint else album_metadata_service.get_album_metadata(artist, title)
        completions.append(CompletionIntent(artist, title, partial["last_played"], metadata, hint))

    return PreparedTracking(len(tracks), completions, cursor, partials)


def _legacy_cursor(cursor: str | None) -> str | None:
    if not cursor:
        return None
    try:
        return cursor if isoparse(cursor).utcoffset() is not None else None
    except ValueError:
        return None
