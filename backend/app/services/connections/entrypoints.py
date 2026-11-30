"""Coordinate scoped reads and assemble the Connections responses."""

import time
from collections.abc import Iterator
from contextlib import contextmanager

from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.connection_repository import ConnectionRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read

from .album_pairs import suggest_pairs
from .contributors import contributor_payload, describe_person, recurring_people, search_people
from .credits import album_payload, album_summary, collect_albums
from .graph import album_connection_graph_payload, explore_graph
from .models import AlbumConnectionPathSearch
from .paths import (
    MAX_ALBUM_CONNECTION_CONTRIBUTOR_HOPS,
    MAX_ALBUM_CONNECTION_SEARCH_SECONDS,
    album_connection_contributor_payload,
    album_connection_path_payload,
    direct_connections,
    direct_paths,
    find_indirect_paths,
)


MIN_ALBUMS_WITH_FACTS_FOR_CONFIDENT_RESULTS = 5


class ConnectionNotFound(LookupError):
    """The profile or the requested resource in its library does not exist."""


class SameAlbum(ValueError):
    """A pair requires two different albums."""


@contextmanager
def _read_library(sessions: SessionFactory, user_slug: str) -> Iterator[tuple[ConnectionRepository, str]]:
    with sessions() as session:
        begin_read(session)
        user = UserRepository(session).find_by_slug(user_slug)
        if user is None:
            raise ConnectionNotFound(f"User not found: {user_slug}")
        yield ConnectionRepository(session, user.id), user.slug


def recurring_contributors(sessions: SessionFactory, user_slug: str, *, limit: int = 25) -> dict:
    with _read_library(sessions, user_slug) as (library, slug):
        coverage = _coverage(library)
        rows = library.credit_rows()

    people = [contributor_payload(person) for person in recurring_people(rows)[:limit]]
    return {
        "user_slug": slug,
        "coverage": coverage,
        "results": people,
        "insufficient_data_reason": _insufficient_data_reason(coverage, people),
    }


def search_recurring_contributors(
    sessions: SessionFactory, user_slug: str, *, query: str = "", limit: int = 25, offset: int = 0,
) -> dict:
    with _read_library(sessions, user_slug) as (library, slug):
        rows = library.credit_rows()

    results, total = search_people(rows, query, limit=limit, offset=offset)
    return {
        "user_slug": slug,
        "query": query,
        "offset": offset,
        "limit": limit,
        "total": total,
        "results": results,
    }


def person_detail(sessions: SessionFactory, user_slug: str, person_key: str) -> dict:
    with _read_library(sessions, user_slug) as (library, _):
        rows = library.credit_rows(person_key=person_key)
    if not rows:
        raise ConnectionNotFound(f"Contributor not found for user: {person_key}")
    return describe_person(rows, person_key)


def suggested_album_pairs(sessions: SessionFactory, user_slug: str, *, limit: int = 12) -> dict:
    with _read_library(sessions, user_slug) as (library, slug):
        coverage = _coverage(library)
        rows = library.credit_rows()

    pairs = suggest_pairs(rows, limit)
    return {
        "user_slug": slug,
        "coverage": coverage,
        "results": pairs,
        "insufficient_data_reason": _insufficient_data_reason(coverage, pairs),
    }


def connection_graph(
    sessions: SessionFactory,
    user_slug: str,
    *,
    contributor_limit: int = 12,
    album_limit_per_contributor: int = 6,
    album_limit: int = 48,
    focus_node_id: str | None = None,
) -> dict:
    with _read_library(sessions, user_slug) as (library, slug):
        coverage = _coverage(library)
        rows = library.credit_rows()

    nodes, edges = explore_graph(
        rows,
        contributor_limit=contributor_limit,
        album_limit_per_contributor=album_limit_per_contributor,
        album_limit=album_limit,
        focus_node_id=focus_node_id,
    )
    return {
        "user_slug": slug,
        "coverage": coverage,
        "nodes": nodes,
        "edges": edges,
        "insufficient_data_reason": _insufficient_data_reason(coverage, nodes),
    }


def album_connection_graph(
    sessions: SessionFactory,
    user_slug: str,
    *,
    album_a_id: int,
    album_b_id: int,
) -> dict:
    if album_a_id == album_b_id:
        raise SameAlbum("Choose two different albums.")

    started_at = time.monotonic()
    deadline = started_at + MAX_ALBUM_CONNECTION_SEARCH_SECONDS
    album_ids = {album_a_id, album_b_id}
    library_rows = None
    graph_build_ms = 0
    with _read_library(sessions, user_slug) as (library, slug):
        albums = {row.album_id: album_summary(row) for row in library.album_details(album_ids)}
        missing = album_ids - albums.keys()
        if missing:
            raise ConnectionNotFound(f"Album not found for user library: {sorted(missing)}")
        coverage = _coverage(library)
        endpoints = library.credit_rows(album_ids=album_ids)
        shared_people, both_connected = direct_connections(endpoints, album_a_id, album_b_id)
        if not shared_people and both_connected and time.monotonic() < deadline:
            library_rows = library.credit_rows()

    if shared_people:
        search = direct_paths(shared_people, album_a_id, album_b_id)
    elif not both_connected:
        search = AlbumConnectionPathSearch(paths=[])
    elif library_rows is None:
        search = AlbumConnectionPathSearch(paths=[], limited=True, limited_reason="time_limit")
    else:
        search, graph_build_ms = find_indirect_paths(
            library_rows, album_a_id, album_b_id, deadline=deadline,
        )

    best_path = search.paths[0] if search.paths else None
    intermediate_ids = {
        album_id
        for path in search.paths
        for album_id in path.album_ids[1:-1]
    }
    albums.update(collect_albums(endpoints))
    if library_rows is not None and intermediate_ids:
        albums.update(collect_albums(row for row in library_rows if row.album_id in intermediate_ids))
    nodes, edges = album_connection_graph_payload(
        shared_people, album_a_id, album_b_id, albums, best_path=best_path,
    )
    shared = [
        album_connection_contributor_payload(person, album_a_id, album_b_id)
        for person in shared_people
    ]
    return {
        "user_slug": slug,
        "coverage": coverage,
        "album_a": album_payload(albums[album_a_id]),
        "album_b": album_payload(albums[album_b_id]),
        "nodes": nodes,
        "edges": edges,
        "shared_contributors": shared,
        "best_path": album_connection_path_payload(best_path, albums) if best_path else None,
        "alternate_paths": [album_connection_path_payload(path, albums) for path in search.paths[1:]],
        "no_direct_connection": not shared,
        "no_path": not search.limited and not search.paths,
        "max_contributor_hops": MAX_ALBUM_CONNECTION_CONTRIBUTOR_HOPS,
        "search_status": "limited" if search.limited else "complete",
        "search_limited_reason": search.limited_reason,
        "search_elapsed_ms": round((time.monotonic() - started_at) * 1000),
        "search_time_limit_ms": MAX_ALBUM_CONNECTION_SEARCH_SECONDS * 1000,
        "search_graph_build_ms": graph_build_ms,
        "search_states_examined": search.states_examined,
        "search_edges_examined": search.edges_examined,
        "search_max_queue_size": search.max_queue_size,
        "insufficient_data_reason": _insufficient_data_reason(coverage, nodes),
    }


def _coverage(library: ConnectionRepository) -> dict:
    album_count, albums_with_facts, fact_count = library.coverage_counts()
    return {
        "library_album_count": album_count,
        "albums_with_facts": albums_with_facts,
        "projected_fact_count": fact_count,
        "coverage_ratio": albums_with_facts / album_count if album_count else 0,
    }


def _insufficient_data_reason(coverage: dict, results: list[dict]) -> str | None:
    if coverage["library_album_count"] == 0:
        return "empty_library"
    if coverage["albums_with_facts"] == 0:
        return "no_projected_credit_facts"
    if coverage["albums_with_facts"] < MIN_ALBUMS_WITH_FACTS_FOR_CONFIDENT_RESULTS:
        return "low_credit_fact_coverage"
    if not results:
        return "no_recurring_contributors_after_filters"
    return None
