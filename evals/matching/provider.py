"""Offline responses at the application client boundary. No matching mocks."""

from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import socket
from unittest.mock import patch

from backend.app.clients import listenbrainz, musicbrainz as mb

from .schema import Case


SPOTIFY_ALBUM_ID = "evaluationAlbum"


class MissingResponse(RuntimeError):
    """An unexpected provider request invalidates this evaluation."""


@contextmanager
def offline_catalog(case: Case):
    """Replay the declared album catalog and negative recording searches.

    Global patches are scoped to one serial replay. An unknown key must never
    look like a legitimate empty result, even if a provider catches errors.
    """
    group = case.group
    source = case.source or case.reference
    releases = {release["id"]: release for release in (case.reference, source)}
    url = f"https://open.spotify.com/album/{SPOTIFY_ALBUM_ID}"
    target, entity = ("release-group", group) if case.group_only else ("release", source)
    link = {"target-type": target, target: {"id": entity["id"]}}
    calls = Counter()
    searches = set()
    for play in case.plays:
        artist = play.artist
        if play.provider == "spotify" and play.artists:
            artist = ", ".join(a.strip() for a in play.artists)
        searches.add((artist.strip(), play.title.strip(), (play.album or group["title"]).strip()))

    failures = []

    def missing(reason):
        failures.append(f"{case.name}: {reason}")
        raise MissingResponse(failures[-1])

    def deny_network(*args, **kwargs):
        missing("Network access attempted during offline evaluation")

    def page(*items):
        return mb.Page(items, True, len(items))

    responses = {
        "spotify_album_links": {(url,): page(link)},
        "album_release": {(key,): release for key, release in releases.items()},
        "album_group": {(group["id"],): group},
        "album_releases": {(group["id"],): page(*releases.values())},
        "find_recordings": {(artist, title): page() for artist, title, _ in searches},
        "find_album_groups": {(artist, album): page(group) for a, _, album in searches for artist in (a, "")},
    }

    def handler(name):
        def fetch(*args, **kwargs):
            calls[name] += 1
            if name == "find_album_groups":
                kwargs.pop("broad", None)
            if kwargs or args not in responses[name]:
                missing(f"no {name} fixture for {args!r} {kwargs!r}")
            return deepcopy(responses[name][args])
        return fetch

    def lookup_recordings(queries):
        calls["listenbrainz.lookup_recordings"] += 1
        for query in queries:
            if (query.artist, query.title, query.release) not in searches:
                missing(f"no ListenBrainz fixture for {query!r}")
        return {}

    with ExitStack() as stack:
        stack.enter_context(patch.object(socket, "getaddrinfo", deny_network))
        stack.enter_context(patch.object(socket.socket, "connect", deny_network))
        stack.enter_context(patch.object(socket.socket, "connect_ex", deny_network))
        for operation in responses:
            stack.enter_context(patch.object(mb, operation, handler(operation)))
        stack.enter_context(patch.object(listenbrainz, "lookup_recordings", lookup_recordings))
        yield calls
        if failures:
            raise MissingResponse(failures[0])
