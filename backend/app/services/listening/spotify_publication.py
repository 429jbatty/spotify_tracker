"""Qualify direct Spotify editions after standard publication in the same transaction."""

from collections import defaultdict

from backend.app.database.listening_validation import track_positions
from backend.app.database.models.listening import ListeningAlbum
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.listening.legacy_guard import LegacyOverlap, ManualOverlap
from backend.app.database.repositories.listening.spotify_publication import (
    edition_rows, overlaps_history, pin_spotify, single_track_mirror,
)
from backend.app.database.repositories.listening.transaction import require_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.release_tracklist_cache import get_tracklist
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.listening_rules import qualifies
from backend.app.services.metadata.reference import same_credit, same_words

from .completion import hold_history_overlap, rebuild_affected
from .qualification import qualify
from .spotify_shadow import coherent, edition_play


def _matches_slot(slot, submitted, album_artist, recording=None):
    """Missing recording IDs need affirmative evidence at this exact source position."""
    if not slot:
        return False
    if recording and slot.get("recording_mbid"):
        return recording == slot["recording_mbid"]
    return (same_words(submitted.title, slot["title"])
            and same_credit(submitted.artist, slot.get("artist") or album_artist, slot.get("artist_names", ())))


def _safe_album(session, rows):
    """Use the resolver's verified identity, never infer an album from poll text."""
    first, event, _ = rows[0]
    if not event.album_id:
        return None
    album = session.get(ListeningAlbum, event.album_id)
    if not album.release_mbid or not album.tracklist_json or album.metadata_json.get("primary_type") != "Album":
        return None
    standard = track_positions(album.tracklist_json)
    source_id = (event.resolution_json or {}).get("verified_release_mbid")
    shorter = first.total < sum(t.get("eligible", True) for t in standard.values())
    if shorter and not source_id:
        return None
    source = standard if source_id == album.release_mbid else None
    if source_id and not source and (saved := get_tracklist(session, source_id)):
        if saved[0] != album.release_group_mbid:
            return None
        source = track_positions(saved[1])
    if source and len(source) != first.total:
        return None
    # A bonus designation is relative to the standard edition. Require
    # corroboration of the entire prefix on a different, verified release.
    bonus = any((event.resolution_json or {}).get("reason") == "bonus_track" for _, event, _ in rows)
    if bonus and (not source or source_id == album.release_mbid):
        return None
    mapped = set()
    for play, event, submitted in rows:
        proof = event.resolution_json or {}
        if (event.album_id != album.id or proof.get("group_mbid") != album.release_group_mbid
                or proof.get("album_basis") != "verified_provider" or proof.get("verified_release_mbid") != source_id):
            return None
        if bonus:
            slot = source.get(play.credit.slot)
            if (not _matches_slot(slot, submitted, album.artist) or not slot.get("eligible", True)
                    or not slot.get("duration_ms") or not submitted.duration_ms
                    or abs(slot["duration_ms"] - submitted.duration_ms) > 1000
                    or (proof.get("recording_mbid") and proof["recording_mbid"] != slot.get("recording_mbid"))):
                return None
            if event.resolution_status == "resolved" and proof.get("reason") == "bonus_track":
                continue
        if event.resolution_status == "resolved" and proof.get("reason") == "matched_position":
            position = tuple(proof.get("matched_position") or ())
            if not position or position in mapped or (source_id == album.release_mbid and position != play.credit.slot):
                return None
            recording = proof.get("source_recording_mbid") or proof.get("reference_recording_mbid")
            if source and not _matches_slot(source.get(play.credit.slot), submitted, album.artist, recording):
                return None
            mapped.add(position)
            continue
        # Duration or recording uncertainty may prevent standard credit. Require
        # exact title and participants on the independently verified edition.
        if (shorter or event.resolution_status != "pending" or proof.get("reason") != "position_not_established"
                or not source or not _matches_slot(source.get(play.credit.slot), submitted, album.artist)):
            return None
    return album


def _publish(session, prefix, rows, now_us):
    album = _safe_album(session, rows)
    first, event, submitted = rows[0]
    user_id = event.user_id
    if not album or overlaps_history(session, user_id, album.id, prefix):
        return
    if first.total == 1 and single_track_mirror(session, event, submitted):
        return
    attempts = AlbumAttemptRepository(session, user_id)
    try:
        # Roll back provisional links and status changes together on a legacy veto.
        with session.begin_nested():
            attempts.clear_working_matches([a for a in attempts.for_album(album.id) if a.published_at_us is None])
            snapshot = pin_spotify(session, album, rows, prefix.start_us, now_us)
            links = []
            for play, event, _ in rows:
                if event.resolution_status == "pending":
                    event.resolution_json = {**event.resolution_json, "reason": "spotify_native_position"}
                    event.resolution_status = "resolved"
                    event.next_check_us = None
                disc, number = play.credit.slot
                links.append(dict(event_id=event.id, disc_position=disc, track_position=number, match_method="position"))
            session.flush()
            attempts.replace_matches(snapshot.id, links)
            ListeningLibraryRepository(session, user_id).publish_automatic(snapshot.id, now_us=now_us)
    except ManualOverlap as overlap:
        hold_history_overlap(session, (event for _, event, _ in rows), prefix.start_us, prefix.crossing_us, overlap)
    except LegacyOverlap:
        return
    rebuild_affected(session, {(user_id, album.id)}, now_us)


def publish_spotify_prefixes(session, applied_events, now_us):
    """Only a newly applied direct poll decision may activate its own prefix."""
    require_write(session)
    profiles = defaultdict(set)
    for user_id, event_id in applied_events:
        profiles[user_id].add(event_id)
    for user_id, touched in profiles.items():
        editions = defaultdict(dict)
        for event, submitted in edition_rows(session, user_id, touched):
            play = edition_play(dict(event_id=event.id, time_us=event.listened_at_us,
                                     report=event.original_report_json, excluded=event.excluded_from_completion))
            if play:
                editions[play.album][event.id] = play, event, submitted
        for edition in editions.values():
            plays = [row[0] for row in edition.values()]
            albums = {e.album_id for _, e, _ in edition.values() if e.album_id}
            total = plays[0].total
            if len(albums) != 1 or not qualifies(len(plays), total) or not coherent(plays):
                continue
            album_id = albums.pop()
            attempts = AlbumAttemptRepository(session, user_id)
            sealed = [(a.window_start_us, attempts.progress(a.id, as_of_us=now_us).crossing_us)
                      for a in attempts.for_album(album_id) if a.published_at_us is not None]
            sealed.extend(SongEventRepository(session).history_overlap_boundaries(user_id, album_id))
            for prefix in qualify((p.credit for p in plays), total=total, first=(1, 1), sealed=sealed):
                if touched.intersection(prefix.event_ids):
                    _publish(session, prefix, [edition[i] for i in prefix.event_ids], now_us)
