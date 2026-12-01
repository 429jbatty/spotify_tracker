import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from rapidfuzz import fuzz
from sqlalchemy import func, select
from unidecode import unidecode

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.config import get_settings
from backend.app.job_database import job_session_factory
from backend.app.logging_config import configure_logging
from backend.app.database.models import Album, AlbumListen, UserAlbum
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.services.metadata import entrypoints as refresh
from backend.app.services.metadata.scoring import normalize


NEAR_MATCH_TITLE_THRESHOLD = 92
NEAR_MATCH_ARTIST_THRESHOLD = 96
SAFE_REASONS = {"same_release_group_mbid", "exact_normalized_artist_album"}


@dataclass(frozen=True)
class AlbumSummary:
    id: int
    artist: str
    name: str
    album_key: str
    release_group_mbid: str | None
    source: str
    listen_count: int
    user_count: int


@dataclass(frozen=True)
class DuplicateGroup:
    reason: str
    albums: tuple[AlbumSummary, ...]
    score: int | None = None

    @property
    def safe_to_apply(self) -> bool:
        mbids = {release_group_identity(album.release_group_mbid) for album in self.albums}
        mbids.discard(None)
        if self.reason not in SAFE_REASONS or len(mbids) > 1:
            return False
        if self.reason == "same_release_group_mbid":
            return True
        identities = {normalized_artist_title_identity(album.artist, album.name) for album in self.albums}
        return len(identities) == 1


def _normalized_identity(album: AlbumSummary) -> str:
    return f"{normalize(album.artist)} - {normalize(album.name)}"


def _near_text(value: str) -> str:
    text = unidecode(value.casefold())
    return " ".join(text.split())


def _near_artist(album: AlbumSummary) -> str:
    return _near_text(album.artist)


def _near_title(album: AlbumSummary) -> str:
    return _near_text(album.name)


def _has_conflicting_release_group(left: AlbumSummary, right: AlbumSummary) -> bool:
    return bool(
        left.release_group_mbid
        and right.release_group_mbid
        and left.release_group_mbid != right.release_group_mbid
    )


def _near_match_score(left: AlbumSummary, right: AlbumSummary) -> int | None:
    if _has_conflicting_release_group(left, right):
        return None

    artist_score = fuzz.token_set_ratio(_near_artist(left), _near_artist(right))
    if artist_score < NEAR_MATCH_ARTIST_THRESHOLD:
        return None

    title_score = fuzz.ratio(_near_title(left), _near_title(right))
    if title_score < NEAR_MATCH_TITLE_THRESHOLD:
        return None

    return round(min(artist_score, title_score))


def _album_summaries(session) -> list[AlbumSummary]:
    rows = session.execute(
        select(
            Album,
            func.count(func.distinct(AlbumListen.id)).label("listen_count"),
            func.count(func.distinct(UserAlbum.id)).label("user_count"),
        )
        .outerjoin(AlbumListen, AlbumListen.album_id == Album.id)
        .outerjoin(UserAlbum, UserAlbum.album_id == Album.id)
        .group_by(Album.id)
        .order_by(Album.artist, Album.name, Album.id)
    ).all()

    return [
        AlbumSummary(
            id=album.id,
            artist=album.artist,
            name=album.name,
            album_key=album.album_key,
            release_group_mbid=album.release_group_mbid,
            source=album.source,
            listen_count=int(listen_count or 0),
            user_count=int(user_count or 0),
        )
        for album, listen_count, user_count in rows
    ]


def _group_by(items: Iterable[AlbumSummary], key_fn) -> list[tuple[str, list[AlbumSummary]]]:
    grouped: dict[str, list[AlbumSummary]] = {}
    for item in items:
        key = key_fn(item)
        if not key:
            continue
        grouped.setdefault(key, []).append(item)
    return [(key, group) for key, group in grouped.items() if len(group) > 1]


def find_duplicate_groups(session) -> list[DuplicateGroup]:
    albums = _album_summaries(session)
    groups: list[DuplicateGroup] = []
    grouped_ids: set[frozenset[int]] = set()

    for _, group in _group_by(albums, lambda album: release_group_identity(album.release_group_mbid)):
        ids = frozenset(album.id for album in group)
        grouped_ids.add(ids)
        groups.append(
            DuplicateGroup(
                reason="same_release_group_mbid",
                albums=tuple(sorted(group, key=lambda album: album.id)),
            )
        )

    for _, group in _group_by(albums, _normalized_identity):
        ids = frozenset(album.id for album in group)
        if ids in grouped_ids:
            continue
        grouped_ids.add(ids)
        groups.append(
            DuplicateGroup(
                reason="exact_normalized_artist_album",
                albums=tuple(sorted(group, key=lambda album: album.id)),
            )
        )

    for index, left in enumerate(albums):
        for right in albums[index + 1 :]:
            ids = frozenset({left.id, right.id})
            if ids in grouped_ids:
                continue
            score = _near_match_score(left, right)
            if score is not None:
                grouped_ids.add(ids)
                groups.append(
                    DuplicateGroup(
                        reason="near_normalized_artist_album",
                        albums=(left, right),
                        score=round(score),
                    )
                )

    return sorted(
        groups,
        key=lambda group: (
            0 if group.safe_to_apply else 1,
            group.reason,
            group.albums[0].artist.casefold(),
            group.albums[0].name.casefold(),
        ),
    )


def _merge_target(group: DuplicateGroup) -> AlbumSummary:
    return sorted(
        group.albums,
        key=lambda album: (
            album.release_group_mbid is None,
            album.source != "musicbrainz",
            -album.listen_count,
            -album.user_count,
            album.id,
        ),
    )[0]


def apply_duplicate_groups(repository: AlbumLibrary, groups: list[DuplicateGroup]) -> list[str]:
    actions = []
    merged_ids: set[int] = set()
    for group in groups:
        if not group.safe_to_apply:
            continue
        active_albums = [album for album in group.albums if album.id not in merged_ids]
        if len(active_albums) < 2:
            continue
        active_group = DuplicateGroup(
            reason=group.reason,
            albums=tuple(active_albums),
            score=group.score,
        )
        # The report spans all profiles. Validate the entire group before the
        # first merge, since each merge commits its profile-scoped changes.
        try:
            for album in active_albums:
                repository.require_member(album.id)
        except KeyError as exc:
            actions.append(f"skipped {active_group.reason}: {exc.args[0]}")
            continue
        target = _merge_target(active_group)
        for source in active_albums:
            if source.id == target.id:
                continue
            repository.merge(source.id, target.id)
            merged_ids.add(source.id)
            actions.append(
                f"merged {source.id} into {target.id} ({active_group.reason})"
            )
    return actions


def refresh_candidates(
    sessions, profile: refresh.OperatorProfile, candidates: list[refresh.RefreshSelection],
) -> list[str]:
    actions = []
    for selection in candidates:
        album_id = selection.target.album_id
        try:
            refresh.refresh_operator_album(sessions, profile, selection)
        except KeyError:
            actions.append(f"skipped {album_id}: already merged or missing")
        except Exception as exc:
            status, detail = refresh.refresh_failure(exc)
            actions.append(f"skipped {album_id}: {status}: {detail}")
        else:
            actions.append(f"refreshed {album_id}")
    return actions


def print_report(groups: list[DuplicateGroup], actions: list[str] | None = None) -> None:
    safe_count = sum(1 for group in groups if group.safe_to_apply)
    print(f"Duplicate groups: {len(groups)} ({safe_count} safe to apply)")
    if actions:
        print("\nActions:")
        for action in actions:
            print(f"- {action}")

    for group in groups:
        score = f", score={group.score}" if group.score is not None else ""
        safety = "safe" if group.safe_to_apply else "review"
        print(f"\n[{safety}] {group.reason}{score}")
        target = _merge_target(group) if group.safe_to_apply else None
        for album in group.albums:
            marker = " -> target" if target and album.id == target.id else ""
            print(
                f"- id={album.id}{marker}; {album.artist} - {album.name}; "
                f"rg={album.release_group_mbid or '-'}; listens={album.listen_count}; "
                f"users={album.user_count}; source={album.source}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Report and safely merge likely duplicate albums.",
    )
    parser.add_argument("--user-slug", required=True, help="Profile whose library may be merged.")
    parser.add_argument("--apply", action="store_true", help="Apply safe merges.")
    parser.add_argument(
        "--refresh-candidates",
        action="store_true",
        help="Refresh reported candidates before the final report/apply step.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override the configured database URL.",
    )
    args = parser.parse_args()
    configure_logging()

    database_url = args.database_url or get_settings().database_url

    actions: list[str] = []
    with job_session_factory(database_url) as sessions:
        with sessions() as session:
            profile = refresh.pin_operator_profile(session, args.user_slug)
            groups = find_duplicate_groups(session)
        if args.refresh_candidates:
            candidates = {
                album.id: refresh.RefreshSelection.from_album(album)
                for group in groups for album in group.albums
            }
            actions.extend(refresh_candidates(sessions, profile, [candidates[key] for key in sorted(candidates)]))
        if args.refresh_candidates or args.apply:
            with sessions() as session:
                groups = find_duplicate_groups(session)
                if args.apply:
                    repository = AlbumLibrary(session, refresh.require_operator_profile(session, profile))
                    actions.extend(apply_duplicate_groups(repository, groups))
                    groups = find_duplicate_groups(session)

    print_report(groups, actions)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
