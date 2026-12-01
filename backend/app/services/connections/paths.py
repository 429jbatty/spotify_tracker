"""Find and explain short credit paths between selected library albums."""

import time
from collections import deque
from collections.abc import Iterable, Iterator
from typing import TypeVar

from sqlalchemy import Row

from .credits import (
    album_payload, collect_contributors, graph_credit_count, primary_graph_role, role_rank,
)
from .models import (
    AlbumConnectionPath, AlbumConnectionPathSearch, AlbumConnectionStep, AlbumFactSummary,
    ContributorSummary,
)

MAX_ALBUM_CONNECTION_CONTRIBUTOR_HOPS = 4
MAX_ALBUM_CONNECTION_ALTERNATES = 3
MAX_ALBUM_CONNECTION_PATHS = 1 + MAX_ALBUM_CONNECTION_ALTERNATES
MAX_ALBUM_CONNECTION_SEARCH_SECONDS = 5
MAX_ALBUM_CONNECTION_SEARCH_STATES = 10_000
MAX_ALBUM_CONNECTION_SEARCH_EDGES = 50_000
MAX_ALBUM_CONNECTION_SEARCH_QUEUE_SIZE = 20_000
MAX_ALBUM_CONNECTION_ALBUMS_PER_CONTRIBUTOR = 250

_T = TypeVar("_T")


def direct_connections(
    rows: list[Row], album_a_id: int, album_b_id: int,
) -> tuple[list[ContributorSummary], bool]:
    """Find shared graph links and determine whether both endpoints can be traversed."""
    by_album: dict[int, list[ContributorSummary]] = {album_a_id: [], album_b_id: []}
    for person in collect_contributors(rows).values():
        for album_id, album in person.albums.items():
            if graph_credit_count(album.role_buckets):
                by_album[album_id].append(person)

    shared_keys = {person.person_key for person in by_album[album_b_id]}
    shared = sorted(
        (person for person in by_album[album_a_id] if person.person_key in shared_keys),
        key=lambda person: (
            -sum(graph_credit_count(person.albums[album_id].role_buckets)
                 for album_id in (album_a_id, album_b_id)),
            role_rank(primary_graph_role(person.albums[album_a_id].role_buckets)),
            person.person_name.casefold(),
            person.person_key,
        ),
    )
    return shared, bool(by_album[album_a_id] and by_album[album_b_id])


def direct_paths(
    contributors: list[ContributorSummary], album_a_id: int, album_b_id: int,
) -> AlbumConnectionPathSearch:
    limited = len(contributors) > MAX_ALBUM_CONNECTION_PATHS
    return AlbumConnectionPathSearch(
        paths=[
            AlbumConnectionPath(steps=[
                AlbumConnectionStep(
                    contributor=person,
                    from_album_id=album_a_id,
                    to_album_id=album_b_id,
                    role_bucket=_connection_step_role(person, album_a_id, album_b_id),
                )
            ])
            for person in contributors[:MAX_ALBUM_CONNECTION_PATHS]
        ],
        limited=limited,
        limited_reason="result_limit" if limited else None,
    )


def find_indirect_paths(
    rows: list[Row], album_a_id: int, album_b_id: int, *, deadline: float,
) -> tuple[AlbumConnectionPathSearch, int]:
    started_at = time.monotonic()
    if started_at >= deadline:
        return AlbumConnectionPathSearch(paths=[], limited=True, limited_reason="time_limit"), 0
    try:
        people = collect_contributors(_before_deadline(rows, deadline), graph_roles_only=True)
        by_album: dict[int, list[ContributorSummary]] = {}
        for person in _before_deadline(people.values(), deadline):
            for album_id in _before_deadline(person.albums, deadline):
                by_album.setdefault(album_id, []).append(person)
    except TimeoutError:
        return (
            AlbumConnectionPathSearch(paths=[], limited=True, limited_reason="time_limit"),
            round((time.monotonic() - started_at) * 1000),
        )

    build_ms = round((time.monotonic() - started_at) * 1000)
    return _search_album_connection_paths(by_album, album_a_id, album_b_id, deadline=deadline), build_ms


def _before_deadline(items: Iterable[_T], deadline: float) -> Iterator[_T]:
    for item in items:
        if time.monotonic() >= deadline:
            raise TimeoutError
        yield item


def _search_album_connection_paths(
    contributors_by_album: dict[int, list[ContributorSummary]],
    album_a_id: int,
    album_b_id: int,
    *,
    deadline: float,
) -> AlbumConnectionPathSearch:
    paths: list[AlbumConnectionPath] = []
    seen_paths: set[tuple[tuple[int, ...], tuple[str, ...]]] = set()
    queue = deque([(album_a_id, [], frozenset({album_a_id}), frozenset())])
    seen_states = {(album_a_id, frozenset({album_a_id}), frozenset())}
    states_examined = 0
    edges_examined = 0
    max_queue_size = 1
    expansion_limited = False

    def result(*, limited: bool = False, reason: str | None = None):
        return AlbumConnectionPathSearch(
            paths=sorted(paths, key=_album_connection_path_sort_key),
            limited=limited,
            limited_reason=reason,
            states_examined=states_examined,
            edges_examined=edges_examined,
            max_queue_size=max_queue_size,
        )

    while queue:
        if time.monotonic() >= deadline:
            return result(limited=True, reason="time_limit")

        if states_examined >= MAX_ALBUM_CONNECTION_SEARCH_STATES:
            return result(limited=True, reason="state_limit")

        current_album_id, steps, used_albums, used_contributors = queue.popleft()
        states_examined += 1
        if len(steps) >= MAX_ALBUM_CONNECTION_CONTRIBUTOR_HOPS:
            continue

        for contributor in _rank_album_path_contributors(
            contributors_by_album.get(current_album_id, [])
        ):
            if time.monotonic() >= deadline:
                return result(limited=True, reason="time_limit")
            if contributor.person_key in used_contributors:
                continue
            ranked_album_ids = _rank_contributor_path_albums(contributor)
            if len(ranked_album_ids) > MAX_ALBUM_CONNECTION_ALBUMS_PER_CONTRIBUTOR:
                expansion_limited = True
                ranked_album_ids = ranked_album_ids[:MAX_ALBUM_CONNECTION_ALBUMS_PER_CONTRIBUTOR]
            for next_album_id in ranked_album_ids:
                if time.monotonic() >= deadline:
                    return result(limited=True, reason="time_limit")
                if edges_examined >= MAX_ALBUM_CONNECTION_SEARCH_EDGES:
                    return result(limited=True, reason="edge_limit")
                edges_examined += 1
                if next_album_id == current_album_id:
                    continue
                if next_album_id in used_albums and next_album_id != album_b_id:
                    continue
                next_steps = [
                    *steps,
                    AlbumConnectionStep(
                        contributor=contributor,
                        from_album_id=current_album_id,
                        to_album_id=next_album_id,
                        role_bucket=_connection_step_role(
                            contributor,
                            current_album_id,
                            next_album_id,
                        ),
                    ),
                ]
                if next_album_id == album_b_id:
                    path = AlbumConnectionPath(steps=next_steps)
                    path_key = (tuple(path.album_ids), tuple(path.contributor_keys))
                    if path_key not in seen_paths:
                        seen_paths.add(path_key)
                        paths.append(path)
                    if len(paths) >= MAX_ALBUM_CONNECTION_PATHS:
                        return result(limited=True, reason="result_limit")
                    continue
                if len(next_steps) < MAX_ALBUM_CONNECTION_CONTRIBUTOR_HOPS:
                    next_used_albums = used_albums | {next_album_id}
                    next_used_contributors = used_contributors | {contributor.person_key}
                    state = (next_album_id, next_used_albums, next_used_contributors)
                    if state in seen_states:
                        continue
                    if len(queue) >= MAX_ALBUM_CONNECTION_SEARCH_QUEUE_SIZE:
                        return result(limited=True, reason="queue_limit")
                    seen_states.add(state)
                    queue.append((next_album_id, next_steps, next_used_albums, next_used_contributors))
                    max_queue_size = max(max_queue_size, len(queue))

    return result(
        limited=expansion_limited,
        reason="expansion_limit" if expansion_limited else None,
    )


def _rank_album_path_contributors(
    contributors: list[ContributorSummary],
) -> list[ContributorSummary]:
    return sorted(
        contributors,
        key=lambda contributor: (
            role_rank(primary_graph_role(contributor.role_buckets)),
            -sum(contributor.role_buckets.values()),
            contributor.person_name.casefold(),
            contributor.person_key,
        ),
    )


def _rank_contributor_path_albums(contributor: ContributorSummary) -> list[int]:
    return [
        album.album_id
        for album in sorted(
            contributor.albums.values(),
            key=lambda album: (
                role_rank(primary_graph_role(album.role_buckets)),
                -sum(album.role_buckets.values()),
                album.artist.casefold(),
                album.name.casefold(),
                album.album_id,
            ),
        )
    ]


def _connection_step_role(
    contributor: ContributorSummary,
    from_album_id: int,
    to_album_id: int,
) -> str:
    combined = contributor.albums[from_album_id].role_buckets + contributor.albums[to_album_id].role_buckets
    return primary_graph_role(combined)


def _album_connection_path_sort_key(path: AlbumConnectionPath):
    evidence = sum(
        graph_credit_count(step.contributor.albums[album_id].role_buckets)
        for step in path.steps
        for album_id in (step.from_album_id, step.to_album_id)
    )
    identity_penalty = sum(
        0 if "mbid" in step.contributor.identity_resolution else 1
        for step in path.steps
    )
    best_role_rank = min((role_rank(step.role_bucket) for step in path.steps), default=99)
    return (
        path.hop_count,
        identity_penalty,
        -evidence,
        best_role_rank,
        tuple(step.contributor.person_name.casefold() for step in path.steps),
        tuple(path.album_ids),
        tuple(path.contributor_keys),
    )


def album_connection_contributor_payload(
    contributor: ContributorSummary,
    album_a_id: int,
    album_b_id: int,
) -> dict:
    album_a = contributor.albums[album_a_id]
    album_b = contributor.albums[album_b_id]
    return {
        "person_key": contributor.person_key,
        "person_name": contributor.person_name,
        "person_mbid": contributor.person_mbid,
        "role_buckets": dict(contributor.role_buckets.most_common()),
        "album_a_role_buckets": dict(album_a.role_buckets.most_common()),
        "album_b_role_buckets": dict(album_b.role_buckets.most_common()),
        "raw_roles": dict((album_a.raw_roles + album_b.raw_roles).most_common(10)),
        "quality_flags": sorted(album_a.quality_flags | album_b.quality_flags),
        "identity_resolution": sorted(album_a.identity_resolution | album_b.identity_resolution),
        "ingestion_versions": sorted(album_a.ingestion_versions | album_b.ingestion_versions),
    }


def album_connection_path_payload(
    path: AlbumConnectionPath,
    album_summaries: dict[int, AlbumFactSummary],
) -> dict:
    steps = []
    for index, step in enumerate(path.steps, start=1):
        from_album = album_summaries[step.from_album_id]
        to_album = album_summaries[step.to_album_id]
        from_roles = step.contributor.albums[step.from_album_id].role_buckets
        to_roles = step.contributor.albums[step.to_album_id].role_buckets
        role_bucket = step.role_bucket
        steps.append(
            {
                "step_number": index,
                "from_album": album_payload(from_album),
                "to_album": album_payload(to_album),
                "contributor": {
                    "person_key": step.contributor.person_key,
                    "person_name": step.contributor.person_name,
                    "person_mbid": step.contributor.person_mbid,
                    "role_bucket": role_bucket,
                    "role_buckets": dict(step.contributor.role_buckets.most_common()),
                    "raw_roles": dict(
                        (
                            step.contributor.albums[step.from_album_id].raw_roles
                            + step.contributor.albums[step.to_album_id].raw_roles
                        ).most_common(10)
                    ),
                    "quality_flags": sorted(
                        step.contributor.albums[step.from_album_id].quality_flags
                        | step.contributor.albums[step.to_album_id].quality_flags
                    ),
                    "identity_resolution": sorted(step.contributor.identity_resolution),
                    "ingestion_versions": sorted(step.contributor.ingestion_versions),
                },
                "from_album_role_buckets": dict(from_roles.most_common()),
                "to_album_role_buckets": dict(to_roles.most_common()),
                "explanation": _step_explanation(
                    step.contributor.person_name, from_album, to_album,
                    primary_graph_role(from_roles), primary_graph_role(to_roles),
                ),
            }
        )

    intermediate_names = [
        album_summaries[album_id].name
        for album_id in path.album_ids[1:-1]
        if album_id in album_summaries
    ]
    explanation = (
        "This is the shortest credit path found after excluding default identity and primary-artist noise."
        if path.hop_count == 1
        else (
            f"This is a {path.hop_count}-step credit path through "
            f"{_join_names(intermediate_names)}, found after excluding default identity and primary-artist noise."
        )
    )
    return {
        "path_id": "path:" + "->".join(
            [
                f"album:{path.album_ids[0]}",
                *[
                    part
                    for step in path.steps
                    for part in (f"contributor:{step.contributor.person_key}", f"album:{step.to_album_id}")
                ],
            ]
        ),
        "hop_count": path.hop_count,
        "album_ids": path.album_ids,
        "contributor_keys": path.contributor_keys,
        "steps": steps,
        "explanation": explanation,
    }


def _step_explanation(
    person: str, first: AlbumFactSummary, second: AlbumFactSummary, first_role: str, second_role: str,
) -> str:
    if first_role == second_role:
        return f"{person} connects {first.name} to {second.name} through {_role_label(first_role)} credits."
    return (
        f"{person} connects {first.name} ({_role_label(first_role)}) "
        f"to {second.name} ({_role_label(second_role)})."
    )


def _role_label(role_bucket: str) -> str:
    return {"writer_composer": "writing/composition", "mixing_mastering": "mixing/mastering"}.get(
        role_bucket, role_bucket,
    )


def _join_names(names: list[str]) -> str:
    if not names:
        return "intermediate albums"
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"
