"""Select and render a graph of albums and people linked by credits."""

from collections import Counter

from sqlalchemy import Row

from .contributors import recurring_people
from .credits import graph_credit_count, primary_graph_role
from .models import AlbumConnectionPath, AlbumFactSummary, ContributorSummary


def explore_graph(
    rows: list[Row],
    *,
    contributor_limit: int,
    album_limit_per_contributor: int,
    album_limit: int,
    focus_node_id: str | None,
) -> tuple[list[dict], list[dict]]:
    people = [
        person for person in recurring_people(rows)
        if graph_credit_count(person.role_buckets)
    ]
    focused_album_id = _focused_album_id(focus_node_id)
    if focused_album_id is not None:
        people.sort(key=lambda person: not (
            focused_album_id in person.albums
            and graph_credit_count(person.albums[focused_album_id].role_buckets)
        ))
    elif focus_node_id and focus_node_id.startswith("contributor:"):
        people.sort(key=lambda person: _contributor_id(person) != focus_node_id)

    album_nodes: dict[int, dict] = {}
    contributor_nodes = []
    edges = []
    for person in people[:contributor_limit]:
        contributor_nodes.append(_contributor_node(person))
        albums = [album for album in person.albums.values() if graph_credit_count(album.role_buckets)]
        albums.sort(key=lambda album: (
            album.album_id != focused_album_id,
            -graph_credit_count(album.role_buckets),
            album.artist.casefold(),
            album.name.casefold(),
            album.album_id,
        ))
        for album in albums[:album_limit_per_contributor]:
            if album.album_id not in album_nodes:
                if len(album_nodes) >= album_limit:
                    continue
                album_nodes[album.album_id] = _album_node(album)
            edges.append(_credit_edge(person, album, album_nodes[album.album_id]))

    return [*contributor_nodes, *_finish_albums(album_nodes)], edges


def album_connection_graph_payload(
    contributors: list[ContributorSummary],
    album_a_id: int,
    album_b_id: int,
    albums: dict[int, AlbumFactSummary],
    *,
    best_path: AlbumConnectionPath | None,
) -> tuple[list[dict], list[dict]]:
    path_people = [step.contributor for step in best_path.steps] if best_path else []
    # Direct paths reuse the same summaries as the shared contributor list.
    people = {person.person_key: person for person in [*path_people, *contributors]}
    shown_album_ids = {album_a_id, album_b_id}
    if best_path:
        shown_album_ids.update(best_path.album_ids)
    album_nodes = {
        album_id: _album_node(album, include_evidence=True)
        for album_id, album in albums.items()
        if album_id in shown_album_ids
    }
    edges = [
        _credit_edge(person, person.albums[album_id], album_nodes[album_id])
        for person in people.values()
        for album_id in sorted(shown_album_ids & person.albums.keys())
    ]
    return [*map(_contributor_node, people.values()), *_finish_albums(album_nodes)], edges


def _focused_album_id(focus_node_id: str | None) -> int | None:
    if focus_node_id and focus_node_id.startswith("album:"):
        try:
            return int(focus_node_id.removeprefix("album:"))
        except ValueError:
            pass
    return None


def _contributor_id(person: ContributorSummary) -> str:
    return f"contributor:{person.person_key}"


def _contributor_node(person: ContributorSummary) -> dict:
    return {
        "id": _contributor_id(person),
        "type": "contributor",
        "label": person.person_name,
        "person_key": person.person_key,
        "person_mbid": person.person_mbid,
        "connected_album_count": len(person.albums),
        "distinct_primary_artist_count": len(person.artist_keys),
        "role_buckets": dict(person.role_buckets.most_common()),
        "quality_flags": sorted(person.quality_flags),
        "identity_resolution": sorted(person.identity_resolution),
        "ingestion_versions": sorted(person.ingestion_versions),
    }


def _album_node(album: AlbumFactSummary, *, include_evidence: bool = False) -> dict:
    return {
        "id": f"album:{album.album_id}",
        "type": "album",
        "label": album.name,
        "album_id": album.album_id,
        "album_key": album.album_key,
        "artist": album.artist,
        "image_url": album.image_url,
        "role_buckets": Counter(album.role_buckets) if include_evidence else Counter(),
        "quality_flags": set(album.quality_flags) if include_evidence else set(),
        "identity_resolution": set(album.identity_resolution) if include_evidence else set(),
        "ingestion_versions": set(album.ingestion_versions) if include_evidence else set(),
        "connected_contributor_count": 0,
    }


def _credit_edge(person: ContributorSummary, album: AlbumFactSummary, album_node: dict) -> dict:
    album_node["role_buckets"].update(album.role_buckets)
    album_node["quality_flags"].update(album.quality_flags)
    album_node["identity_resolution"].update(album.identity_resolution)
    album_node["ingestion_versions"].update(album.ingestion_versions)
    album_node["connected_contributor_count"] += 1
    role = primary_graph_role(album.role_buckets)
    source, target = _contributor_id(person), album_node["id"]
    return {
        "id": f"{source}->{target}:{role}",
        "source": source,
        "target": target,
        "role_bucket": role,
        "raw_roles": dict(album.raw_roles.most_common(10)),
        "quality_flags": sorted(album.quality_flags),
        "identity_resolution": sorted(album.identity_resolution),
        "ingestion_versions": sorted(album.ingestion_versions),
    }


def _finish_albums(album_nodes: dict[int, dict]) -> list[dict]:
    for node in album_nodes.values():
        node["role_buckets"] = dict(node["role_buckets"].most_common())
        for field in ("quality_flags", "identity_resolution", "ingestion_versions"):
            node[field] = sorted(node[field])
    return list(album_nodes.values())
