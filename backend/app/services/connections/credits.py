"""Interpret stored credit facts and retain evidence for each album and person."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable

from sqlalchemy import Row

from .models import AlbumFactSummary, ContributorSummary


ROLE_PRIORITY = ("producer", "writer_composer", "mixing_mastering", "engineering", "performer")
DEFAULT_EXCLUDED_FLAGS = {"primary_artist_candidate", "unresolved_identity", "generic_instrument"}
DEFAULT_EXCLUDED_NAMES = {"[traditional]", "traditional", "[unknown]", "unknown", "anonymous"}


def normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_text.casefold()).strip()


def artist_key(artist: str, artist_mbid: str | None) -> str:
    return f"mbid:{artist_mbid}" if artist_mbid else f"name:{normalize(artist)}"


def role_rank(role: str) -> int:
    return ROLE_PRIORITY.index(role) if role in ROLE_PRIORITY else 99


def graph_credit_count(roles: Counter[str]) -> int:
    return sum(roles[role] for role in ROLE_PRIORITY)


def primary_graph_role(roles: Counter[str]) -> str:
    return min(
        (role for role in ROLE_PRIORITY if roles[role]),
        key=lambda role: (-roles[role], role_rank(role)),
        default="other",
    )


def is_default_excluded(row: Row) -> bool:
    return (
        row.role_bucket == "primary_artist"
        or not DEFAULT_EXCLUDED_FLAGS.isdisjoint(row.quality_flags_json or [])
        or normalize(row.person_name) in DEFAULT_EXCLUDED_NAMES
    )


def collect_contributors(
    rows: Iterable[Row], *, include_noise: bool = False, graph_roles_only: bool = False,
) -> dict[str, ContributorSummary]:
    people: dict[str, ContributorSummary] = {}
    for row in rows:
        if graph_roles_only and row.role_bucket not in ROLE_PRIORITY:
            continue
        if not include_noise and is_default_excluded(row):
            continue
        person = people.get(row.person_key)
        if person is None:
            person = ContributorSummary(row.person_key, row.person_name, row.person_mbid)
            people[row.person_key] = person
        person.artist_keys.add(artist_key(row.artist, row.artist_mbid))
        _add_evidence(person, row)
        _add_evidence(_album_summary(person.albums, row), row)
    return people


def collect_albums(rows: Iterable[Row]) -> dict[int, AlbumFactSummary]:
    albums: dict[int, AlbumFactSummary] = {}
    for row in rows:
        _add_evidence(_album_summary(albums, row), row)
    return albums


def album_summary(row: Row) -> AlbumFactSummary:
    image_url = row.image_url
    if row.local_image_path:
        filename = row.local_image_path.removeprefix("artwork/").lstrip("/")
        image_url = f"/media/artwork/{filename}"
    return AlbumFactSummary(row.album_id, row.album_key, row.artist, row.name, row.artist_mbid, image_url)


def _album_summary(albums: dict[int, AlbumFactSummary], row: Row) -> AlbumFactSummary:
    if row.album_id not in albums:
        albums[row.album_id] = album_summary(row)
    return albums[row.album_id]


def _add_evidence(summary: AlbumFactSummary | ContributorSummary, row: Row) -> None:
    summary.role_buckets[row.role_bucket] += 1
    summary.raw_roles[row.raw_role] += 1
    summary.quality_flags.update(row.quality_flags_json or [])
    summary.identity_resolution.add(row.identity_resolution)
    summary.ingestion_versions.add(row.ingestion_version)


def album_payload(album: AlbumFactSummary) -> dict:
    return {
        "album_id": album.album_id,
        "album_key": album.album_key,
        "artist": album.artist,
        "name": album.name,
        "role_buckets": dict(album.role_buckets.most_common()),
        "raw_roles": dict(album.raw_roles.most_common(10)),
        "quality_flags": sorted(album.quality_flags),
        "identity_resolution": sorted(album.identity_resolution),
        "ingestion_versions": sorted(album.ingestion_versions),
    }
