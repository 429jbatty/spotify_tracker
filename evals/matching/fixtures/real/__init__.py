"""Curated music facts from the 2026-12-21 catalog cache and public provider fields.

Only music metadata is retained. The case timeline is synthetic, in catalog order.
Dates, formats and ranking fields in the reconstructed MusicBrainz envelopes are
fixture controls that keep the designated standard first. Track recording IDs,
titles, credits, lengths and disc/track positions are from cached tracklists.
A Last.fm input recording is a claim; it need not be the catalog recording.
"""

from itertools import groupby
import json
from pathlib import Path

from ...schema import Case, Play


def _track(row, artist):
    credit = row.get("artist", artist)
    return {
        "position": str(row["position"]),
        "title": row["title"],
        "length": row["length"],
        "artist-credit-phrase": credit,
        "artist-credit": [{"name": name} for name in row.get("names", [credit])],
        "recording": {
            "id": row["recording"],
            "title": row.get("recording_title", row["title"]),
            "disambiguation": row.get("disambiguation", ""),
        },
    }


def _release(data, *, source=False):
    media = []
    rows = data["source_tracks" if source else "standard_tracks"]
    for number, disc in groupby(rows, key=lambda row: row["disc"]):
        tracks = [_track(row, data["artist"]) for row in disc]
        media.append({
            "position": str(number), "format": "CD",
            "track-count": len(tracks), "track-list": tracks,
        })
    return {
        "id": data["source" if source else "reference"],
        "title": data["album" if source else "title"],
        "artist-credit": [{"name": name} for name in (
            data.get("album_artists", [data["artist"]]) if source else [data["artist"]]
        )],
        "status": "Official", "date": "2001" if source else "2000",
        "release-group": {"id": data["group"]},
        "medium-list": media, "medium-count": len(media),
    }


def _play(data, row, index):
    spotify = data["provider"] == "spotify"
    return Play(
        provider=data["provider"], seconds=index * 180,
        title=row["title"], artist=row["artist"], album=data["album"],
        artists=tuple(row["artist"].split(", ")) if spotify else (),
        expected=tuple(row["expected"]) if row["expected"] else None,
        position=tuple(row["position"]) if spotify else None,
        duration_ms=row.get("duration_ms"),
        recording=row.get("recording"), release=None if spotify else data["source"],
    )


def cases():
    """Read explicit answers separately from simulated provider responses."""
    for path in sorted(Path(__file__).parent.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        group = {
            "id": data["group"], "title": data["title"], "primary-type": "Album",
            "artist-credit": [{"name": data["artist"], "artist": {
                "id": data["artist_id"], "name": data["artist"],
            }}],
            "secondary-type-list": [], "first-release-date": "2000", "ext:score": "100",
        }
        plays = tuple(_play(data, row, i) for i, row in enumerate(data["plays"], 1))
        crossing = data["crossing_play"]
        yield Case(
            name=data["name"], category=data["category"], rationale=data["rationale"],
            group=group, reference=_release(data), plays=plays,
            source=_release(data, source=True) if "source_tracks" in data else None,
            album_artists=tuple(data.get("album_artists", [])),
            group_only=data["source"] is None, policy=data["policy"],
            listens=(plays[crossing - 1].seconds,) if crossing else (),
        )
