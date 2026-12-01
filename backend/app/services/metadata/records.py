"""Shape MusicBrainz releases, tracks, and credit evidence for the catalog."""

ENRICHED_CREDIT_INGESTION_VERSION = "musicbrainz_credit_v2"


def _extract_tracks_and_credits(release):
    tracklist = []

    for medium in release.get("medium-list", []):
        for track in medium.get("track-list", []):
            recording = track.get("recording") or {}
            tracklist.append(
                {
                    "position": track.get("position"),
                    "title": track.get("title") or recording.get("title"),
                    "credits": _extract_recording_credits(recording),
                    "recording_mbid": recording.get("id"),
                }
            )

    return tracklist


def _extract_credit_attributes(raw_credit):
    attributes = []
    for attr in raw_credit.get("attributes", []):
        if isinstance(attr, dict):
            value = attr.get("attribute")
        else:
            value = attr
        if value:
            attributes.append(str(value))
    return attributes


def _credit_role(credit_type: str, source_scope: str) -> str:
    if source_scope == "work":
        return f"work {credit_type}"
    return credit_type


def _extract_artist_relation_credits(relations, source_scope: str = "recording"):
    credits = []
    for raw_credit in relations:
        credit_type = raw_credit.get("type")
        artist = raw_credit.get("artist", {})
        name = artist.get("name")
        if not credit_type or not name:
            continue

        attributes = _extract_credit_attributes(raw_credit)
        artist_mbid = artist.get("id")
        credits.append(
            {
                "name": name,
                "artist_mbid": artist_mbid,
                "role": _credit_role(credit_type, source_scope),
                "raw_credit_type": credit_type,
                "attributes": attributes,
                "source_scope": source_scope,
                "identity_resolution": "mbid" if artist_mbid else "normalized_name",
                "ingestion_version": ENRICHED_CREDIT_INGESTION_VERSION,
            }
        )

    return credits


def _extract_recording_credits(recording: dict):
    credits = _extract_artist_relation_credits(recording.get("artist-relation-list", []))

    for work_relation in recording.get("work-relation-list", []):
        work = work_relation.get("work", {})
        credits.extend(
            _extract_artist_relation_credits(
                work.get("artist-relation-list", []),
                source_scope="work",
            )
        )

    return credits or {}


def artist_credit_name(artist_credit):
    return (
        artist_credit.get("name")
        or artist_credit.get("artist", {}).get("name")
        or artist_credit.get("artist", {}).get("sort-name")
    )


def build_album_record(release_group, release, image_url=None):
    release_group_mbid = release_group["id"]
    primary_artist_credit = release_group["artist-credit"][0]
    canonical_artist = artist_credit_name(primary_artist_credit)
    artist_mbid = primary_artist_credit["artist"]["id"]
    canonical_title = release_group["title"]
    first_release_date = release_group.get("first-release-date")

    tracklist = _extract_tracks_and_credits(release)

    tags = [t["name"] for t in release_group.get("tag-list", [])]
    genres = [g["name"] for g in release_group.get("genre-list", [])]

    labels = release.get("label-info-list", [])
    label = labels[0].get("label", {}).get("name") if labels else None

    # Split date
    date_parts = (
        first_release_date.split("-") if first_release_date else [None, None, None]
    )
    year, month, day = (date_parts + [None, None, None])[:3]

    return {
        "artist": canonical_artist,
        "artist_mbid": artist_mbid,
        "name": canonical_title,
        "primary_type": release_group.get("primary-type"),
        "secondary_types": release_group.get("secondary-type-list", []),
        "release_group_mbid": release_group_mbid,
        "release_mbid": release["id"],
        "label": label,
        "release_year": int(year) if year else None,
        "release_month": int(month) if month else None,
        "release_day": int(day) if day else None,
        "tracklist": tracklist,
        "genres": genres,
        "tags": tags,
        "image_url": image_url,
        "source": "musicbrainz",
    }


def metadata_match_confidence(record: dict | None) -> int:
    if not record:
        return 0
    match = record.get("_musicbrainz_match") or {}
    if not match:
        return 100
    try:
        return int(match.get("confidence") or 0)
    except (TypeError, ValueError):
        return 0
