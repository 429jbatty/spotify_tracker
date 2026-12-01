from collections import Counter
from dataclasses import dataclass, field


@dataclass
class AlbumFactSummary:
    album_id: int
    album_key: str
    artist: str
    name: str
    artist_mbid: str | None
    image_url: str | None = None
    role_buckets: Counter[str] = field(default_factory=Counter)
    raw_roles: Counter[str] = field(default_factory=Counter)
    quality_flags: set[str] = field(default_factory=set)
    identity_resolution: set[str] = field(default_factory=set)
    ingestion_versions: set[str] = field(default_factory=set)


@dataclass
class ContributorSummary:
    person_key: str
    person_name: str
    person_mbid: str | None
    artist_keys: set[str] = field(default_factory=set)
    role_buckets: Counter[str] = field(default_factory=Counter)
    raw_roles: Counter[str] = field(default_factory=Counter)
    quality_flags: set[str] = field(default_factory=set)
    identity_resolution: set[str] = field(default_factory=set)
    ingestion_versions: set[str] = field(default_factory=set)
    albums: dict[int, AlbumFactSummary] = field(default_factory=dict)


@dataclass
class AlbumConnectionStep:
    contributor: ContributorSummary
    from_album_id: int
    to_album_id: int
    role_bucket: str


@dataclass
class AlbumConnectionPath:
    steps: list[AlbumConnectionStep]

    @property
    def contributor_keys(self) -> list[str]:
        return [step.contributor.person_key for step in self.steps]

    @property
    def album_ids(self) -> list[int]:
        if not self.steps:
            return []
        album_ids = [self.steps[0].from_album_id]
        album_ids.extend(step.to_album_id for step in self.steps)
        return album_ids

    @property
    def hop_count(self) -> int:
        return len(self.steps)


@dataclass
class AlbumConnectionPathSearch:
    paths: list[AlbumConnectionPath]
    limited: bool = False
    limited_reason: str | None = None
    states_examined: int = 0
    edges_examined: int = 0
    max_queue_size: int = 0
