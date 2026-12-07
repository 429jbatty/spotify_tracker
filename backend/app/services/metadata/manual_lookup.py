"""Resolve explicit library input with the shared MusicBrainz catalog rules."""

from urllib.parse import urlsplit

from backend.app.clients import musicbrainz as mb

from .listening_lookup import AlbumContext, BatchBudget, IdentityConflict, ListeningAlbumLookup
from .reference import public_mbid


def spotify_album_id(url):
    """Validate a Spotify album URL and return its provider identifier."""
    if not url:
        return None
    parts = urlsplit(url)
    identifier = parts.path.removesuffix("/").removeprefix("/album/")
    if (parts.scheme != "https" or parts.netloc != "open.spotify.com"
            or not parts.path.startswith("/album/") or not identifier.isascii()
            or not identifier.isalnum() or len(identifier) > 64):
        raise ValueError("Enter a Spotify album URL.")
    return identifier


def manual_identity(fields):
    """Find the owner-supplied identity claims before any provider work.

    Args:
        fields: Validated create request with optional provider links and UUIDs.
    """
    group, release = fields.get("release_group_mbid"), fields.get("release_mbid")
    if fields.get("musicbrainz_url"):
        parts = urlsplit(fields["musicbrainz_url"])
        path = parts.path.strip("/").split("/")
        if (parts.scheme != "https" or parts.netloc != "musicbrainz.org" or len(path) != 2
                or path[0] not in ("release-group", "release") or not public_mbid(path[1])):
            raise ValueError("Enter a MusicBrainz release or release-group URL.")
        specified = group if path[0] == "release-group" else release
        if specified and specified != path[1]:
            raise IdentityConflict("The MusicBrainz URL and supplied identity disagree.")
        if path[0] == "release-group":
            group = path[1]
        else:
            release = path[1]
    if any(value and not public_mbid(value) for value in (group, release)):
        raise ValueError("Enter valid MusicBrainz identifiers.")
    return AlbumContext(fields["name"], fields["artist"], True, group,
                        (release,) if release else (), spotify_album_id(fields.get("spotify_url")))


def find_manual_metadata(facts, context, now_us):
    """Choose a verified group and its existing or newly selected reference.

    Explicit identities use the same group/provider checks as event resolution.
    Text-only input is allowed to establish a unique album without inventing song
    evidence. A manual action can retain its private display fields on a miss.

    Args:
        facts: Read-only catalog and lookup cache access.
        context: Owner-selected artist/title and optional provider identifiers.
        now_us: Timestamp for evaluating lookup state.
    """
    budget = BatchBudget()
    lookup = ListeningAlbumLookup(facts, budget, now_us)
    provider = lookup.provider_claim(context, [])
    release_id = next(iter(context.release_mbids), None)
    release = budget.fetch(mb.album_release, release_id) if release_id else None
    if release_id and (not release or not public_mbid((release.get("release-group") or {}).get("id"))):
        return None
    identities = {value for value in (
        context.group_mbid, ((release or {}).get("release-group") or {}).get("id"),
        provider[0] if provider else None,
    ) if value}
    if len(identities) > 1:
        raise IdentityConflict("The supplied MusicBrainz and Spotify album identities disagree.")
    if identities:
        group_id = next(iter(identities))
    else:
        if context.spotify_album:
            return None
        local = [album.group for album in facts("title", context.title)]
        candidates = lookup.manual_text_candidates(context, local)
        if len(candidates) != 1:
            return None
        group_id = candidates[0]["id"]
    current = facts("group", group_id)
    group = current.group if current and current.group.get("primary-type") else budget.fetch(mb.album_group, group_id)
    if not group or group.get("id") != group_id or not group.get("title"):
        return None
    if current and current.reference:
        return group, None, None
    reference, selected, _ = lookup.representative(group)
    return group, reference, selected
