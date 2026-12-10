"""Safe display origins derived only from a listen's own evidence."""

from collections import defaultdict

from sqlalchemy import select

from backend.app.database.models.listening import (
    AttemptEvent, IngestionSource, ListeningAlbumListen, SongEvent,
)

PROVIDER_ORIGINS = {
    ("spotify", "connection"): "spotify_sync",
    ("spotify", "import"): "spotify_import",
    ("lastfm", "import"): "lastfm_import",
}
LEGACY_ORIGINS = {
    "manual": "manual", "spotify_sync": "spotify_sync",
    "spotify_import": "spotify_import", "spotify_export": "spotify_import",
    "spotify_export_upload": "spotify_import", "lastfm": "lastfm_import",
    "lastfm_import": "lastfm_import", "csv": "csv_upload", "csv_upload": "csv_upload",
}


def listen_origins(listen, *, automatic=None):
    """Normalize recorded provenance without guessing from album metadata."""
    if listen.source == "manual":
        return ["manual"]
    if listen.source == "legacy":
        original = (listen.legacy_context_json or {}).get("original_source")
        return [LEGACY_ORIGINS.get(str(original or "").strip().lower(), "unknown")]
    return sorted(set(automatic or ["unknown"]))


def automatic_origins(session, user_id, *, album_id=None):
    """Load all completed-listen origins in one same-profile evidence query.

    Only credited events contribute. No account, receipt or payload data is read
    into the public projection, and duplicate reports do not add new origins.
    """
    query = select(ListeningAlbumListen.id, IngestionSource.provider, IngestionSource.kind).join(
        AttemptEvent, (AttemptEvent.attempt_id == ListeningAlbumListen.attempt_id)
        & (AttemptEvent.user_id == ListeningAlbumListen.user_id),
    ).join(SongEvent, (SongEvent.id == AttemptEvent.event_id) & (SongEvent.user_id == AttemptEvent.user_id)).join(
        IngestionSource, (IngestionSource.id == SongEvent.ingestion_source_id)
        & (IngestionSource.user_id == SongEvent.user_id),
    ).where(ListeningAlbumListen.user_id == user_id, ListeningAlbumListen.source == "automatic")
    if album_id is not None:
        query = query.where(ListeningAlbumListen.album_id == album_id)
    origins = defaultdict(set)
    for listen_id, provider, kind in session.execute(query.distinct()):
        origins[listen_id].add(PROVIDER_ORIGINS.get((provider, kind), "unknown"))
    return {listen_id: sorted(values) for listen_id, values in origins.items()}
