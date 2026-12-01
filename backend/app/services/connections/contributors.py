"""Rank, search and describe contributors in a profile's library."""

from sqlalchemy import Row

from .credits import album_payload, collect_contributors, normalize
from .models import AlbumFactSummary, ContributorSummary


MIN_ALBUMS_FOR_RECURRING = 2
MIN_PRIMARY_ARTISTS_FOR_RECURRING = 2


def recurring_people(rows: list[Row]) -> list[ContributorSummary]:
    people = collect_contributors(rows)
    return sorted(
        (
            person for person in people.values()
            if len(person.albums) >= MIN_ALBUMS_FOR_RECURRING
            and len(person.artist_keys) >= MIN_PRIMARY_ARTISTS_FOR_RECURRING
        ),
        key=_contributor_sort_key,
    )


def search_people(rows: list[Row], query: str, *, limit: int, offset: int) -> tuple[list[dict], int]:
    terms = [term for token in query.split() if (term := normalize(token))]
    people = [
        person for person in recurring_people(rows)
        if _contributor_matches_search(person, terms)
    ]
    return [contributor_payload(person) for person in people[offset : offset + limit]], len(people)


def describe_person(rows: list[Row], person_key: str) -> dict:
    person = collect_contributors(rows, include_noise=True)[person_key]
    albums = _rank_albums(person)
    return {
        **_contributor_payload(person, albums),
        "albums": [album_payload(album) for album in albums],
    }


def contributor_payload(contributor: ContributorSummary) -> dict:
    return _contributor_payload(contributor, _rank_albums(contributor))


def _contributor_matches_search(contributor: ContributorSummary, terms: list[str]) -> bool:
    if not terms:
        return True
    searchable = " ".join(
        [contributor.person_name, *contributor.role_buckets.keys()]
    )
    normalized = normalize(searchable)
    return all(term in normalized for term in terms)


def _contributor_sort_key(contributor: ContributorSummary):
    return (
        -len(contributor.albums),
        -len(contributor.artist_keys),
        contributor.person_name.casefold(),
        contributor.person_key,
    )


def _rank_albums(contributor: ContributorSummary) -> list[AlbumFactSummary]:
    return sorted(
        contributor.albums.values(),
        key=lambda album: (
            album.artist.casefold(),
            album.name.casefold(),
            album.album_id,
        ),
    )


def _contributor_payload(contributor: ContributorSummary, albums: list[AlbumFactSummary]) -> dict:
    return {
        "person_key": contributor.person_key,
        "person_name": contributor.person_name,
        "person_mbid": contributor.person_mbid,
        "identity_resolution": sorted(contributor.identity_resolution),
        "ingestion_versions": sorted(contributor.ingestion_versions),
        "connected_album_count": len(contributor.albums),
        "distinct_primary_artist_count": len(contributor.artist_keys),
        "role_buckets": dict(contributor.role_buckets.most_common()),
        "raw_roles": dict(contributor.raw_roles.most_common(10)),
        "quality_flags": sorted(contributor.quality_flags),
        "representative_albums": [album_payload(album) for album in albums[:5]],
        "representative_artists": _representative_artists(albums),
    }


def _representative_artists(albums: list[AlbumFactSummary]) -> list[str]:
    seen = set()
    artists = []
    for album in albums:
        key = normalize(album.artist)
        if key in seen:
            continue
        seen.add(key)
        artists.append(album.artist)
        if len(artists) >= 5:
            break
    return artists
