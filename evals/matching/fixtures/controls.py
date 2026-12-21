"""Synthetic controls with explicit crossing times, independent of matcher output."""

from dataclasses import replace
from uuid import UUID

from ..schema import Case, Play


def _id(number):
    return str(UUID(int=number))


ARTIST = "Example Quartet"
ALBUM = "Practice Sessions"
CREDIT = [{"name": ARTIST, "artist": {"id": _id(1), "name": ARTIST}}]
GROUP = {
    "id": _id(2), "title": ALBUM, "artist-credit": CREDIT, "primary-type": "Album",
    "first-release-date": "2001-01-01", "secondary-type-list": [], "ext:score": "100",
}
TITLES = (
    "North Window", "The Waiting Room", "Letters", "Lighthouse", "Weather",
    "Long Road", "Grey Skies", "Little Bird", "The Crossing", "Night Train",
)
NINE = tuple(range(1, 10))
TEN = (*NINE, 10)
WINDOW = 48 * 3600


def _release(numbers, *, promo=False, titles=TITLES):
    tracks = [
        {
            "position": str(i), "title": titles[n - 1], "length": "180000",
            "artist-credit": CREDIT,
            "recording": {"id": _id(100 + n), "title": titles[n - 1]},
        }
        for i, n in enumerate(numbers, 1)
    ]
    return {
        "id": _id(4 if promo else 3), "title": ALBUM, "release-group": {"id": GROUP["id"]},
        "status": "Promotion" if promo else "Official", "date": "2001", "artist-credit": CREDIT,
        "medium-count": 1, "medium-list": [{
            "position": "1", "format": "CD", "track-count": len(tracks), "track-list": tracks,
        }],
    }


def _play(number, at=0, provider="spotify"):
    position = (1, number)
    title = TITLES[number - 1]
    if provider == "lastfm":
        return Play(provider, at, title, ARTIST, position, recording=_id(100 + number), release=_id(3))
    return Play(provider, at, title, ARTIST, position, position=position, duration_ms=180_000)


def _sequence(numbers, provider="spotify"):
    return tuple(_play(n, i * 180, provider) for i, n in enumerate(numbers))


def cases():
    """Exercise the 90% rule, identity contradictions and repeat boundaries."""
    standard = _release(TEN)
    for name, numbers, crossings, rationale in [
        ("below-threshold", NINE[:-1], (), "Eight of ten positions cannot qualify."),
        ("exact-threshold", NINE, (1440,), "Nine of ten positions qualify at the ninth play."),
        ("complete-album", TEN, (1440,), "The tenth position cannot move the crossing time."),
        ("shuffle", NINE[::-1], (1440,), "The first window can start at any position."),
        ("repeated-position", (*NINE[:-1], 8, 8), (), "Replaying track eight leaves coverage at 80%."),
        ("restart-before-crossing", (*NINE[:-1], 1, 9), (1620,), "A restart keeps unsealed progress."),
        ("repeat-album", TEN * 2, (1440, 3240), "A distinct first track starts a second listen."),
        ("tail-after-crossing", (*NINE, *TEN[1:]), (1440,), "No first track anchors a close repeat."),
    ]:
        yield Case(name, "coverage", rationale, GROUP, standard, _sequence(numbers), crossings)

    first_eight = _sequence(NINE[:-1])
    yield Case("inclusive-window", "timing", "Track nine arrives exactly 48 hours after the first.",
               GROUP, standard, first_eight + (_play(9, WINDOW),), (WINDOW,))
    yield Case("outside-window", "timing", "One second too late leaves two incomplete windows.",
               GROUP, standard, first_eight + (_play(9, WINDOW + 1),), ())
    later = tuple(replace(p, seconds=WINDOW + 1 + p.seconds) for p in _sequence(TEN[1:]))
    yield Case("later-shuffle", "timing", "A new window after expiry needs no first-track restart.",
               GROUP, standard, _sequence(NINE) + later, (1440, WINDOW + 1441))

    yield Case("scrobble-album", "lastfm", "Supplied release and recording IDs corroborate all ten tracks.",
               GROUP, standard, _sequence(TEN, "lastfm"), (1440,))
    scrobble = _play(1, provider="lastfm")
    yield Case("scrobble-no-recording", "lastfm", "Unique title and artist identify a release track.",
               GROUP, standard, (replace(scrobble, recording=None),), ())
    yield Case("scrobble-no-ids", "lastfm", "Album and song text uniquely corroborate the catalog entry.",
               GROUP, standard, (replace(scrobble, recording=None, release=None),), ())

    split = tuple(_play(n, i * 180, "lastfm" if i % 2 else "spotify") for i, n in enumerate(NINE))
    yield Case("mixed-completion", "mixed", "Neither provider alone contributed enough tracks.",
               GROUP, standard, split, (1440,))
    mirrored = tuple(p for n in NINE for p in (
        _play(n, (n - 1) * 180), _play(n, (n - 1) * 180 + 4, "lastfm"),
    ))
    yield Case("mixed-partial", "mixed", "Sixteen reports cover only eight positions.",
               GROUP, standard, mirrored[:-2], ())
    yield Case("mixed-mirror", "mixed", "Two feeds report the same nine tracks.",
               GROUP, standard, mirrored, (1440,))
    yield Case("one-track-mirror", "mixed", "A mirror four seconds later should not publish a repeat.",
               GROUP, _release([1]), mirrored[:2], (0,), policy=True)

    for name, changes, rationale in [
        ("live-variant", {"title": "North Window - Live"}, "The studio release lacks this performance."),
        ("guest-conflict", {"artist": ARTIST + ", Guest", "title": "North Window (feat. Guest)"},
         "The proposed guest appears nowhere on the release."),
        ("credit-conflict", {"artist": "Different Quartet"}, "Another artist has a song of the same name."),
        ("duration-conflict", {"duration_ms": 240_000}, "The reported track is a minute longer."),
    ]:
        play = replace(_play(1), expected=None, **changes)
        yield Case(name, "contradiction", rationale, GROUP, standard, (play,), ())

    reordered = _release([2, 1, *TEN[2:]], promo=True)
    yield Case("different-order", "edition", "The source opener is track two on the reference.",
               GROUP, standard, (replace(_play(2), position=(1, 1)),), (), source=reordered)
    expanded = _release([*TEN, 11], promo=True, titles=(*TITLES, "Outtake"))
    bonus = replace(_play(1), title="Outtake", position=(1, 11), expected=None)
    yield Case("bonus-track", "edition", "An outtake cannot provide the ninth standard credit.",
               GROUP, standard, first_eight + (replace(bonus, seconds=1440),), (), source=expanded)
    yield Case("single", "eligibility", "All tracks on a Single still cannot establish an album listen.",
               {**GROUP, "primary-type": "Single"}, _release([1]), (replace(_play(1), expected=None),), ())

    # The ninth report is another play of track one with a deliberately corrupted ID.
    # Crediting it as track nine would publish an album that was never completed.
    conflicting = replace(scrobble, seconds=1440, recording=_id(109), expected=None)
    yield Case("conflicting-scrobble", "contradiction",
               "Eight positions plus a repeat with a contradictory ID must not complete an album.",
               GROUP, standard, _sequence(NINE[:-1], "lastfm") + (conflicting,), ())

    repeated = _release(TEN, titles=(*TITLES[:-1], TITLES[0]))
    yield Case("ambiguous-scrobble", "contradiction",
               "Two recordings share a title and credit. No ID or track number distinguishes them.",
               GROUP, repeated, (replace(scrobble, recording=None, expected=None),), ())
