"""Direct poll evidence and immutable provider snapshots for automatic publication."""

from collections import defaultdict

from sqlalchemy import func, select

from backend.app.database.listening_validation import track_positions, uuid_text
from backend.app.database.models.listening import (
    AlbumAttempt, AttemptEvent, IngestionSource, ListeningAlbumListen, SongEvent, SubmittedMetadata,
)
from backend.app.listening_rules import SPOTIFY_RULE_VERSION, WINDOW_US, required_tracks
from backend.app.services.metadata.reference import same_words
from .transaction import require_write


def edition_rows(session, user_id, event_ids):
    """Read only Spotify editions touched by this profile's fenced decisions."""
    album = func.json_extract(SongEvent.original_report_json, "$.supplied_ids.spotify.album_id")
    polls = select(SongEvent, SubmittedMetadata).join(
        SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id,
    ).join(IngestionSource, IngestionSource.id == SongEvent.ingestion_source_id).where(
        SongEvent.user_id == user_id, IngestionSource.user_id == user_id,
        IngestionSource.provider == "spotify", IngestionSource.kind == "connection",
        IngestionSource.transport == "poll", SongEvent.excluded_from_completion == 0,
    )
    editions = polls.with_only_columns(album).where(SongEvent.id.in_(event_ids))
    return session.execute(polls.where(album.in_(editions)).order_by(
        SongEvent.listened_at_us, SongEvent.replay_key, SongEvent.id))


def overlaps_history(session, user_id, album_id, prefix):
    """Keep manual and migrated history separate from provider qualifications."""
    return session.scalar(select(ListeningAlbumListen.id).where(
        ListeningAlbumListen.user_id == user_id, ListeningAlbumListen.album_id == album_id,
        ListeningAlbumListen.source.in_(("legacy", "manual")),
        ListeningAlbumListen.listened_at_us.between(prefix.start_us, prefix.crossing_us),
    ).limit(1)) is not None


def pin_spotify(session, album, rows, start_us, now_us):
    """Pin only observed provider slots. The MBID identifies the album's catalog context."""
    require_write(session)
    play, event, _ = rows[0]
    media = defaultdict(list)
    for item, _, submitted in rows:
        disc, position = item.credit.slot
        media[disc].append({"position": position, "title": submitted.title, "spotify_track_id": item.track})
    snapshot = {
        "provider": "spotify", "album_id": play.album, "total_tracks": play.total,
        "verified_release_mbid": event.resolution_json.get("verified_release_mbid"),
        "media": [{"position": disc, "tracks": tracks} for disc, tracks in sorted(media.items())],
    }
    if len(track_positions(snapshot)) != required_tracks(play.total):
        raise ValueError("Expected exactly one Spotify prefix")
    row = AlbumAttempt(user_id=event.user_id, album_id=album.id, release_mbid=uuid_text(album.release_mbid),
                       tracklist_json=snapshot, rule_version=SPOTIFY_RULE_VERSION, window_start_us=start_us,
                       window_end_us=start_us + WINDOW_US, created_at_us=now_us)
    session.add(row)
    session.flush()
    return row


def single_track_mirror(session, event, submitted):
    """A different feed reporting the same song inside one play cannot prove a restart."""
    source = session.get(IngestionSource, event.ingestion_source_id)
    direct = (source.provider, source.kind, source.transport) == ("spotify", "connection", "poll")
    others = session.execute(select(SongEvent, SubmittedMetadata).join(
        SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id,
    ).join(IngestionSource, IngestionSource.id == SongEvent.ingestion_source_id).join(
        AttemptEvent, AttemptEvent.event_id == SongEvent.id,
    ).join(AlbumAttempt, AlbumAttempt.id == AttemptEvent.attempt_id).where(
        SongEvent.user_id == event.user_id, SongEvent.album_id == event.album_id,
        IngestionSource.provider != source.provider, AlbumAttempt.published_at_us.is_not(None),
        direct or ((IngestionSource.provider == "spotify") & (IngestionSource.kind == "connection")
                   & (IngestionSource.transport == "poll")),
        AlbumAttempt.window_start_us == SongEvent.listened_at_us,
    ))
    for other, track in others:
        duration = submitted.duration_ms or track.duration_ms
        if not duration or abs(event.listened_at_us - other.listened_at_us) >= duration * 1000:
            continue
        recording = (event.resolution_json or {}).get("recording_mbid")
        if recording and recording == (other.resolution_json or {}).get("recording_mbid"):
            return True
        if same_words(submitted.title, track.title) and same_words(submitted.artist, track.artist):
            return True
    return False
