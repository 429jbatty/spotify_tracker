"""Replay frozen Spotify lookup evidence through the worker and compare actual listens."""

from collections import Counter
from dataclasses import replace
from hashlib import sha256
import os
from unittest.mock import patch

from sqlalchemy import select

from backend.app.database.models.listening import AttemptEvent
from backend.app.database.repositories.release_tracklist_cache import put_tracklist
from backend.app.services.listening import resolution
from backend.app.services.metadata.listening_lookup import AlbumSelection, SourceRelease
from backend.app.services.metadata.reference import PositionMatch, Reference

from . import november, replay as runner
from .production import PRIVATE, _selection
from .upgrade_replay import drain, load_capture


START_US = runner.START * runner.SECOND_US
# Reviewed shorter Billie Eilish edition from november.REVIEWS.
SHORTER = "a0d899e7b9f8b37f"
OFFLINE = "8a43dc988f598a0e"


def _play(row, account, now):
    """Reconstruct only captured fields. Keep album and track aliases independent."""
    play = runner.parse_recent_play({
        "played_at": runner.iso_time(START_US + row["offset"]),
        "track": {
            "id": str(row["track"]), "name": row["title"], "artists": [{"name": row["artist"]}],
            "duration_ms": row["duration"], "disc_number": row["disc"], "track_number": row["number"],
            "album": {"id": str(row["album"]), "name": row["release_name"],
                      "album_type": row["kind"], "total_tracks": row["total"]},
        },
    }, account_key=account)
    return runner.validate_play(play, now)


def _frozen_selection(data, row):
    """Mirror position replay. A missing source list permits only the original placement."""
    ref = row.get("ref")
    if not ref:
        return None
    album = data["albums"][ref]
    reference = Reference(ref, album["tracks"])
    source_id = row["source"]
    source = data["sources"].get(source_id) or data["albums"].get(source_id)
    if source_id and not source:
        position = PositionMatch(tuple(row["position"]), "position", None) if row["position"] else None
        group = {"id": album["group"], "title": album["name"], "primary-type": "Album",
                 "artist-credit-phrase": album["artist"]}
        return AlbumSelection(group, row["album_basis"], default=reference, source_release_mbid=source_id,
                              position=position, known_bonus=row["reason"] == "bonus_track")
    edition = SourceRelease(source_id, source["group"], Reference(source_id, source["tracks"])) if source else None
    return _selection(row, album, reference, edition)


def _replay(data, events):
    engine = runner.get_engine("sqlite://")
    indices = {}
    user_ids = []
    now = START_US + max(e["offset"] for e in events) + runner.SECOND_US

    def plan(event, report, *_):
        row = events[indices[event.user_id, event.listened_at_us]]
        selection = _frozen_selection(data, row)
        reason = row["reason"]
        if selection:
            if selection.position:
                reason = "matched_position"
            elif selection.known_bonus:
                reason = "bonus_track"
        status = "resolved" if reason in ("matched_position", "bonus_track") else "pending"
        if reason == "provider_album_metadata_conflict":
            status = "conflict"
        info = resolution._explanation(selection, replace(report[1], recording_mbid=row.get("recording")), None, reason)
        retry = resolution.schedule_retry(event, status, info, now)
        return resolution.EventResolution(event, (), selection, status, info, retry, None, ())

    try:
        runner.Base.metadata.create_all(engine)
        with (
            runner.Session(engine, autoflush=False) as session, runner.operation("metadata_resolution"),
            patch.object(resolution, "_plan_event", plan), patch.object(resolution, "upstream_recordings", return_value={}),
        ):
            with runner.listening_write(session):
                # Frozen planning bypasses normal release-cache writes.
                for release, source in data["sources"].items():
                    put_tracklist(session, release, source["group"], source["tracks"], now)
                for profile in sorted({e["profile"] for e in events}):
                    account = f"sample{profile}"
                    user = runner.UserRepository(session).stage_user(slug=account, display_name=account)
                    user_ids.append(user.id)
                    source = runner.IngestionSourceRepository(session).create(
                        user.id, provider="spotify", kind="connection", transport="poll", account_key=account, now_us=now)
                    plays = []
                    for i, row in enumerate(events):
                        if row["profile"] == profile and not row["excluded"]:
                            indices[user.id, START_US + row["offset"]] = i
                            plays.append(_play(row, account, now))
                    runner.stage_acquisition(session, runner.SourceSnapshot.capture(source),
                                             runner.AcquisitionBatch(plays), now_us=now, checkpoint={})
            # The production multi-profile worker can break equal-rank ties in
            # either profile order. Drain each profile explicitly so this
            # replay does not depend on that incidental ordering.
            for user_id in user_ids:
                drain(session, now, user_id=user_id)
            if len(session.scalars(select(runner.SongEvent.id)).all()) != len(indices):
                raise ValueError("Reconstructed events differ from capture")
            return _published(session, indices)
    finally:
        engine.dispose()


def _published(session, indices):
    event, listen, album = runner.SongEvent, runner.ListeningAlbumListen, runner.ListeningAlbum
    rows = session.execute(select(event.user_id, event.listened_at_us, listen.id,
                                  album.release_group_mbid, listen.listened_at_us)
                           .join(AttemptEvent, event.id == AttemptEvent.event_id)
                           .join(listen, listen.attempt_id == AttemptEvent.attempt_id)
                           .join(album, album.id == listen.album_id))
    return {indices[user, time]: (key, group, crossing - START_US) for user, time, key, group, crossing in rows}


def benchmark(data):
    events = data["feeds"]["spotify"]
    results = []
    for enabled in ("false", "true"):
        with patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED=enabled, ALBUMARY_OPERATION_LOGGING_ENABLED="false"):
            links = _replay(data, events)
        result = november.compare([dict(e, published=links.get(i)) for i, e in enumerate(events)])
        if result["current_only"] or result["ambiguous"]:
            raise ValueError("Unexpected extra or ambiguous publication")
        for i, (_, group, _) in links.items():
            if data["albums"][events[i]["ref"]]["group"] != group:
                raise ValueError("Published group differs from captured identity")
        results.append(result)
    counts = Counter()
    for before, after in zip(*(r["candidates"] for r in results), strict=True):
        if before["published"] and (not after["published"] or before["published"][0][1:] != after["published"][0][1:]):
            raise ValueError("Lost, reassigned or shifted standard listen")
        if after["published"] and not before["published"]:
            fingerprint = sha256(str(after["indices"]).encode()).hexdigest()[:16]
            if fingerprint not in (SHORTER, OFFLINE):
                raise ValueError("Unreviewed native publication")
        counts["retained" if before["published"] else "added" if after["published"] else "held"] += 1
    return dict(counts)


if __name__ == "__main__":
    print(benchmark(load_capture(PRIVATE)))
