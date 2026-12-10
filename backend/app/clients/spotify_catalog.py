"""Read app-scoped Spotify track metadata for hydration and maintenance."""

import os
from dataclasses import dataclass
from typing import Iterable

from requests.exceptions import RequestException
from spotipy import Spotify
from spotipy.exceptions import SpotifyException, SpotifyOauthError
from spotipy.oauth2 import SpotifyClientCredentials


from backend.app.observability import provider_call

SPOTIFY_TRACK_URI_PREFIX = "spotify:track:"
SPOTIFY_TRACK_BATCH_SIZE = 50


class SpotifyCatalogUnavailable(Exception):
    """The provider did not return a trustworthy catalog result."""


@dataclass(frozen=True)
class SpotifyCatalogTrack:
    track_uri: str
    track_id: str
    track_name: str | None
    album_id: str | None
    album_name: str | None
    album_artist_name: str | None
    album_total_tracks: int | None
    album_type: str | None
    disc_number: int | None
    track_number: int | None
    album_images: list[dict]
    album_release_date: str | None
    raw_payload: dict


def spotify_track_id_from_uri(uri: str | None) -> str | None:
    value = (uri or "").strip()
    if not value:
        return None
    if value.startswith(SPOTIFY_TRACK_URI_PREFIX):
        return value.removeprefix(SPOTIFY_TRACK_URI_PREFIX)
    if value.startswith("https://open.spotify.com/track/"):
        return value.rstrip("/").split("/")[-1].split("?")[0]
    return value


def spotify_track_uri(track_id: str | None) -> str | None:
    value = (track_id or "").strip()
    if not value:
        return None
    if value.startswith(SPOTIFY_TRACK_URI_PREFIX):
        return value
    return f"{SPOTIFY_TRACK_URI_PREFIX}{value}"


def resolve_tracks_by_uri(track_uris: Iterable[str | None]) -> dict[str, SpotifyCatalogTrack | None]:
    """Resolve unique Spotify tracks, distinguishing null slots from failed batches.

    Args:
        track_uris: Track references whose order is retained in the batch request.

    Returns:
        One entry per requested URI, including None for an explicit null slot.

    Raises:
        SpotifyCatalogUnavailable: The request failed or its response was malformed.
    """
    track_ids_by_uri = {
        spotify_track_uri(spotify_track_id_from_uri(uri)): spotify_track_id_from_uri(uri)
        for uri in track_uris
        if spotify_track_id_from_uri(uri)
    }
    track_ids_by_uri = {
        uri: track_id
        for uri, track_id in track_ids_by_uri.items()
        if uri and track_id
    }
    if not track_ids_by_uri:
        return {}

    spotify = _catalog_client()
    resolved: dict[str, SpotifyCatalogTrack | None] = {}
    id_to_uri = {track_id: uri for uri, track_id in track_ids_by_uri.items()}
    track_ids = list(id_to_uri)
    for index in range(0, len(track_ids), SPOTIFY_TRACK_BATCH_SIZE):
        batch = track_ids[index : index + SPOTIFY_TRACK_BATCH_SIZE]
        try:
            with provider_call("spotify", "catalog_tracks"):
                response = spotify.tracks(batch)
        except (SpotifyException, SpotifyOauthError, RequestException, ValueError) as exc:
            raise SpotifyCatalogUnavailable("Spotify catalog request failed.") from exc
        tracks = response.get("tracks") if isinstance(response, dict) else None
        if not isinstance(tracks, list) or len(tracks) != len(batch):
            raise SpotifyCatalogUnavailable("Spotify returned an incomplete catalog batch.")
        # Only an explicit null for a requested slot is evidence of absence.
        for track_id, item in zip(batch, tracks):
            if item is None:
                resolved[id_to_uri[track_id]] = None
                continue
            if not isinstance(item, dict) or item.get("id") != track_id:
                raise SpotifyCatalogUnavailable("Spotify returned a catalog track for the wrong request.")
            name = item.get("name")
            artists = item.get("artists")
            if not isinstance(name, str) or not name.strip() or "\0" in name or not isinstance(artists, list) or not artists or any(
                not isinstance(artist, dict) or not isinstance(artist.get("name"), str) or not artist["name"].strip() or "\0" in artist["name"]
                for artist in artists
            ):
                raise SpotifyCatalogUnavailable("Spotify returned malformed catalog track metadata.")
            uri = id_to_uri[track_id]
            album = item.get("album")
            if album is None:
                album = {}
            if not isinstance(album, dict):
                raise SpotifyCatalogUnavailable("Spotify returned malformed catalog album data.")
            album_artists = album.get("artists") or []
            if not isinstance(album_artists, list) or any(
                not isinstance(artist, dict) or (artist.get("name") is not None and not isinstance(artist["name"], str))
                for artist in album_artists
            ):
                raise SpotifyCatalogUnavailable("Spotify returned malformed catalog artist data.")
            resolved[uri] = SpotifyCatalogTrack(
                track_uri=uri,
                track_id=track_id,
                track_name=item.get("name"),
                album_id=album.get("id"),
                album_name=album.get("name"),
                album_artist_name=", ".join(
                    artist.get("name", "")
                    for artist in album_artists
                    if artist.get("name")
                )
                or None,
                album_total_tracks=album.get("total_tracks"),
                album_type=album.get("album_type"),
                disc_number=item.get("disc_number"),
                track_number=item.get("track_number"),
                album_images=album.get("images") or [],
                album_release_date=album.get("release_date"),
                raw_payload=item,
            )
    return resolved


def _catalog_client() -> Spotify:
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SpotifyCatalogUnavailable(
            "SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET are required for Spotify catalog lookup."
        )

    return Spotify(
        client_credentials_manager=SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
        )
    )
