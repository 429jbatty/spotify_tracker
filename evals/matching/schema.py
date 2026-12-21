from dataclasses import dataclass

Position = tuple[int, int]


@dataclass(frozen=True)
class Play:
    provider: str  # spotify or lastfm
    seconds: int  # unique increasing offset in each case
    title: str
    artist: str
    expected: Position | None  # canonical reference position; None = no credit
    position: Position | None = None  # Spotify input
    duration_ms: int | None = None
    recording: str | None = None  # Last.fm input
    release: str | None = None  # Last.fm input
    album: str | None = None  # input defaults to group title
    artists: tuple[str, ...] = ()  # optional ordered Spotify track artists


@dataclass(frozen=True)
class Case:
    name: str
    category: str
    rationale: str
    group: dict  # MusicBrainz client response
    reference: dict  # release client response
    plays: tuple[Play, ...]
    listens: tuple[int, ...]  # expected crossing seconds
    source: dict | None = None  # optional different release; spotify album links to source or reference
    policy: bool = False  # unapproved expectations; report only
    album_artists: tuple[str, ...] = ()  # reported Spotify edition credit
    group_only: bool = False  # Spotify URL identifies the group only


@dataclass(frozen=True)
class Outcome:
    events: tuple[dict, ...]  # resolution_json in plays order
    listens: tuple[tuple[str, int], ...]  # (release group mbid, crossing offset seconds)
    requests: dict[str, int]
    elapsed_ms: float
