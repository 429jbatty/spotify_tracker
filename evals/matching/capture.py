"""Explicit read-only export to private stdout. Runs standalone with the stdlib."""

import gzip
import json
from pathlib import Path
import sqlite3
import sys


# Freeze acquisition before the next Spotify poll with new plays on Dec 21 UTC.
QUERY = """
SELECT s.provider, e.user_id, e.listened_at_us, e.excluded_from_completion,
       e.resolution_json, m.title, m.artist, m.release_name, m.duration_ms,
       json_extract(e.original_report_json,'$.supplied_ids.lastfm.release_mbid') native_release,
       json_extract(e.original_report_json,'$.supplied_ids.lastfm.recording_mbid') native_recording,
       e.received_at_us, CASE WHEN s.provider='spotify'
           THEN json_extract(e.original_report_json,'$.source_payload.track') END spotify,
       a.id album, l.id published
FROM ingestion_sources s JOIN song_events e ON e.ingestion_source_id=s.id
JOIN submitted_metadata m ON m.id=e.submitted_id
LEFT JOIN albums a ON a.id=e.album_id AND a.owner_user_id IS NULL
LEFT JOIN attempt_events ae ON ae.event_id=e.id AND ae.user_id=e.user_id
LEFT JOIN album_listens l ON l.attempt_id=ae.attempt_id AND l.source='automatic'
WHERE s.transport='poll' AND ((s.provider='spotify' AND s.kind='connection')
   OR (s.provider='lastfm' AND s.kind='import'))
  AND e.received_at_us < unixepoch('2026-12-21') * 1000000
ORDER BY e.listened_at_us, e.replay_key, e.id
"""


def capture(db):
    db.row_factory = sqlite3.Row
    profiles, starts, albums, sources, feeds = {}, {}, {}, set(), {}
    published, album_ids, track_ids, listen_ids = {}, {}, {}, {}
    for row in db.execute(QUERY):
        provider = row["provider"]
        key = provider, row["user_id"]
        profile = profiles.setdefault(key, len(profiles))
        offset = row["listened_at_us"] - starts.setdefault(key, row["listened_at_us"])
        if row["published"] is not None:
            published.setdefault(provider, set()).add(row["published"])
        info = json.loads(row["resolution_json"] or "null") or {}
        event = dict(profile=profile, offset=offset, reason=info.get("reason") or "unknown",
                     position=info.get("matched_position"), excluded=bool(row["excluded_from_completion"]))
        if provider == "spotify":
            track = json.loads(row["spotify"])
            edition = track["album"]
            listen = row["published"]
            if not track.get("id") or not edition.get("id"):
                raise ValueError("Missing native identity in Spotify comparison sample")
            event.update(batch=row["received_at_us"] - starts[key],
                         album=album_ids.setdefault(edition["id"], len(album_ids)),
                         track=track_ids.setdefault(track["id"], len(track_ids)),
                         total=edition["total_tracks"], kind=edition["album_type"],
                         published=listen_ids.setdefault(listen, len(listen_ids)) if listen is not None else None,
                         title=row["title"], artist=row["artist"], duration=row["duration_ms"],
                         release_name=row["release_name"], disc=track.get("disc_number"),
                         number=track.get("track_number"))
        feeds.setdefault(provider, []).append(event)
        ref = info.get("reference_release_mbid")
        if not ref or not row["album"] or info.get("primary_type") != "Album":
            continue
        if ref not in albums:
            album = db.execute("""
                SELECT release_group_mbid, name, artist, metadata_json, tracklist_json
                FROM albums WHERE id=? AND release_mbid=?
            """, (row["album"], ref)).fetchone()
            if not album:
                continue
            group, name, artist, metadata, tracks = album
            albums[ref] = dict(group=group, name=name, artist=artist,
                               names=json.loads(metadata).get("artist_credit_names") or [artist],
                               tracks=json.loads(tracks))
        if albums[ref]["group"] != info.get("group_mbid"):
            continue
        source = info.get("verified_release_mbid")
        if source and source != ref:
            sources.add(source)
        # Never feed a recording inferred from the output slot back as an input.
        basis = info.get("recording_basis")
        recording = info.get("recording_mbid") if basis != "matched_track" else None
        event.update(ref=ref, digest=info["reference_digest"], source=source,
                     title=row["title"], artist=row["artist"], duration=row["duration_ms"],
                     reported=info.get("reported_position"), recording=recording,
                     album_basis=info["album_basis"], release_name=row["release_name"],
                     native=bool(provider == "lastfm" and source and source == row["native_release"]
                                 and basis == "supplied" and recording and recording == row["native_recording"]))
    catalog = {}
    for source in sorted(sources):
        hit = db.execute("SELECT group_mbid,tracklist_json FROM release_tracklists WHERE release_mbid=?",
                         (source,)).fetchone()
        if hit:
            catalog[source] = dict(group=hit[0], tracks=json.loads(hit[1]))
    return dict(feeds=feeds, albums=albums, sources=catalog,
                published={p: len(published.get(p, ())) for p in feeds})


if __name__ == "__main__":
    with sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        data = capture(connection)
    sys.stdout.buffer.write(gzip.compress(json.dumps(data, sort_keys=True).encode(), mtime=0))
