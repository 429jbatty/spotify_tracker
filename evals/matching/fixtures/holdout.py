"""Separate validation scenarios. Keep these out of matcher development scores."""

from dataclasses import replace

from ..schema import Case
from .controls import ARTIST, CREDIT, GROUP, NINE, TEN, _id, _play, _release, _sequence


def cases():
    """Stress the last required credit with plausible alternative interpretations."""
    opening = _sequence(NINE[:-1])
    guest = "River Clay"
    featured = _release(TEN)
    featured["medium-list"][0]["track-list"][8]["artist-credit"] = [
        *CREDIT, " feat. ", {"name": guest, "artist": {"id": _id(30), "name": guest}},
    ]
    ninth = _play(9, 1440)
    duet = replace(ninth, title=f"The Crossing (feat. {guest})", artists=(ARTIST, guest))
    yield Case("holdout-guest", "holdout", "The same guest appears in Spotify and MusicBrainz credits.",
               GROUP, featured, opening + (duet,), (1440,))
    for name, play, reason in [
        ("remix", replace(duet, title=f"The Crossing (Club Remix) (feat. {guest})"),
         "Removing a verified guest must preserve a distinct remix qualifier."),
        ("guest-namesake", replace(duet, title="The Crossing (feat. River Gray)", artists=(ARTIST, "River Gray")),
         "Similar guest names identify different performers."),
        ("near-title", replace(duet, title=f"The Crossings (feat. {guest})"),
         "A separate song differs by one letter and lacks recording corroboration."),
    ]:
        yield Case("holdout-" + name, "holdout", reason, GROUP, featured,
                   opening + (replace(play, expected=None),), ())

    standard = _release(TEN)
    # A live scrobble misreports a studio recording ID from the same album.
    live = replace(_play(9, 1440, "lastfm"), title="The Crossing (Live at Noon)", expected=None)
    yield Case("holdout-live-id", "holdout", "A contradictory studio ID cannot make a live performance eligible.",
               GROUP, standard, opening + (live,), ())
    mirror = _play(8, 1264, "lastfm")
    yield Case("holdout-mirror-repeat", "holdout", "A mirror and a replay still cover only eight tracks.",
               GROUP, standard, opening + (mirror, _play(8, 1440)), ())
    yield Case("holdout-repeat-crossing", "holdout", "A real restart after a mirrored crossing can qualify again.",
               GROUP, standard, opening + (ninth, _play(9, 1444, "lastfm")) +
               tuple(_play(n, 1620 + i * 180, "lastfm") for i, n in enumerate(NINE)), (1440, 3060))
