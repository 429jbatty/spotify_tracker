"""Compatibility endpoint for suggested album pairs."""

from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations

from sqlalchemy import Row

from .credits import (
    ROLE_PRIORITY, album_payload, album_summary, artist_key, is_default_excluded, normalize, role_rank,
)
from .models import AlbumFactSummary


@dataclass
class AlbumPairFactSummary:
    album: AlbumFactSummary
    track_count: int = 0
    raw_roles: Counter[str] = field(default_factory=Counter)
    quality_flags: set[str] = field(default_factory=set)
    identity_resolution: set[str] = field(default_factory=set)
    ingestion_versions: set[str] = field(default_factory=set)


@dataclass
class AlbumCreditPairSummary:
    album_a: AlbumPairFactSummary
    album_b: AlbumPairFactSummary
    person_key: str
    person_name: str
    person_mbid: str | None
    role_bucket: str
    raw_roles: Counter[str]
    quality_flags: set[str]
    identity_resolution: set[str]
    ingestion_versions: set[str]

    @property
    def evidence_track_count(self) -> int:
        return self.album_a.track_count + self.album_b.track_count

    @property
    def cross_primary_artist(self) -> bool:
        left = self.album_a.album
        right = self.album_b.album
        return artist_key(left.artist, left.artist_mbid) != artist_key(right.artist, right.artist_mbid)


def suggest_pairs(rows: list[Row], limit: int) -> list[dict]:
    pairs = _build_album_pairs(rows)
    pairs.sort(key=_album_pair_sort_key)
    return [_album_pair_payload(pair) for pair in pairs[:limit]]


def _album_pair_payload(pair: AlbumCreditPairSummary) -> dict:
    return {
        "pair_key": _album_pair_key(pair),
        "album_a": album_payload(pair.album_a.album),
        "album_b": album_payload(pair.album_b.album),
        "contributor": {
            "person_key": pair.person_key,
            "person_name": pair.person_name,
            "person_mbid": pair.person_mbid,
            "role_bucket": pair.role_bucket,
            "raw_roles": dict(pair.raw_roles.most_common(10)),
            "quality_flags": sorted(pair.quality_flags),
            "identity_resolution": sorted(pair.identity_resolution),
            "ingestion_versions": sorted(pair.ingestion_versions),
        },
        "cross_primary_artist": pair.cross_primary_artist,
        "evidence_track_count": pair.evidence_track_count,
    }


def _album_pair_key(pair: AlbumCreditPairSummary) -> str:
    left_id, right_id = sorted([pair.album_a.album.album_id, pair.album_b.album.album_id])
    return f"{left_id}:{right_id}:{pair.person_key}:{pair.role_bucket}"


def _build_album_pairs(rows: list[Row]) -> list[AlbumCreditPairSummary]:
    grouped: dict[tuple[str, str], dict[int, AlbumPairFactSummary]] = {}
    contributor_names: dict[str, tuple[str, str | None]] = {}
    for fact in rows:
        if is_default_excluded(fact):
            continue
        if fact.role_bucket not in ROLE_PRIORITY:
            continue
        contributor_names[fact.person_key] = (fact.person_name, fact.person_mbid)
        role_group = grouped.setdefault((fact.person_key, fact.role_bucket), {})
        summary = role_group.setdefault(
            fact.album_id,
            AlbumPairFactSummary(
                album=album_summary(fact),
            ),
        )
        summary.track_count += int(fact.track_count or 0)
        summary.raw_roles[fact.raw_role] += 1
        summary.quality_flags.update(fact.quality_flags_json or [])
        summary.identity_resolution.add(fact.identity_resolution)
        summary.ingestion_versions.add(fact.ingestion_version)

    pairs: list[AlbumCreditPairSummary] = []
    for (person_key, role_bucket), albums_by_id in grouped.items():
        if len(albums_by_id) < 2:
            continue
        person_name, person_mbid = contributor_names[person_key]
        for album_a, album_b in combinations(
            sorted(albums_by_id.values(), key=lambda item: item.album.album_id),
            2,
        ):
            if _is_duplicate_album_pair(album_a.album, album_b.album):
                continue
            pair = AlbumCreditPairSummary(
                album_a=album_a,
                album_b=album_b,
                person_key=person_key,
                person_name=person_name,
                person_mbid=person_mbid,
                role_bucket=role_bucket,
                raw_roles=album_a.raw_roles + album_b.raw_roles,
                quality_flags=album_a.quality_flags | album_b.quality_flags,
                identity_resolution=album_a.identity_resolution | album_b.identity_resolution,
                ingestion_versions=album_a.ingestion_versions | album_b.ingestion_versions,
            )
            pairs.append(pair)
    return pairs


def _is_duplicate_album_pair(left: AlbumFactSummary, right: AlbumFactSummary) -> bool:
    if left.album_id == right.album_id:
        return True
    if left.album_key and right.album_key and left.album_key == right.album_key:
        return True
    return (
        normalize(left.artist) == normalize(right.artist)
        and normalize(left.name) == normalize(right.name)
    )


def _album_pair_sort_key(pair: AlbumCreditPairSummary):
    return (
        not pair.cross_primary_artist,
        -pair.evidence_track_count,
        role_rank(pair.role_bucket),
        pair.person_name.casefold(),
        pair.album_a.album.artist.casefold(),
        pair.album_a.album.name.casefold(),
        pair.album_b.album.artist.casefold(),
        pair.album_b.album.name.casefold(),
        pair.person_key,
    )
