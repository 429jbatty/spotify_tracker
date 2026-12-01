"""Shared album identity, metadata, artwork and physical album cleanup."""

from collections import defaultdict
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session, aliased, load_only

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.database.models import Album, AlbumCreditFact, AlbumListen, UserAlbum
from backend.app.database.repositories.album_records import (
    catalog_record,
    normalize_album_record,
    normalize_entry_source,
    read_metadata,
    stored_metadata,
)

from backend.app.database.repositories.spotify_tracking_records import TrackingMembership


_ARTWORK_GUARD_COLUMNS = (
    Album.album_key, Album.release_group_mbid, Album.release_mbid,
    Album.image_url, Album.remote_image_url, Album.local_image_path,
)
_ARTWORK_COLUMNS = (Album.id, *_ARTWORK_GUARD_COLUMNS)
_ARTWORK_ID_BATCH_SIZE = 500
_ARTWORK_URL_FIELDS = ("image_url", "remote_image_url")
_RELEASE_DATE_FIELDS = ("release_year", "release_month", "release_day")
_EMPTY_METADATA_VALUES = (None, "", [], {})

TRACKING_IDENTITY_COLUMNS = (Album.id, Album.artist, Album.name, Album.release_group_mbid, Album.source)


class AlbumCatalog:
    def __init__(self, session: Session):
        self.session = session

    def require_by_id(self, album_id: int, *, refresh: bool = False) -> Album:
        album = self.session.get(Album, album_id, populate_existing=refresh)
        if album is None:
            raise KeyError(f"Album id not found: {album_id}")
        return album

    def require_by_key(self, key: str, *, refresh: bool = False) -> Album:
        album = self.find_by_key(key, refresh=refresh)
        if album is None:
            raise KeyError(f"Album key not found: {key}")
        return album

    def find_by_key(self, key: str, *, refresh: bool = False) -> Album | None:
        query = select(Album).where(Album.album_key == key)
        return self.session.scalars(query.execution_options(populate_existing=refresh)).first()

    def id_for_key(self, key: str) -> int | None:
        return self.session.scalar(select(Album.id).where(Album.album_key == key))

    def resolve_identity(self, record: dict[str, Any]) -> Album | None:
        """Resolve a derived record, preferring its release group over a title match."""
        release_group = release_group_identity(record.get("release_group_mbid"))
        pending = [album for album in self.session.new if isinstance(album, Album)]
        if release_group:
            for album in pending:
                if release_group_identity(album.release_group_mbid) == release_group:
                    return album
            matches = self.release_group_candidates(release_group)
            if matches:
                return matches[0]

        identity = _normalized_identity(record)
        candidates = self.normalized_candidates(identity)
        candidates.extend(album for album in pending if album.normalized_identity == identity)
        for album in candidates:
            candidate_release_group = release_group_identity(album.release_group_mbid)
            if not (release_group and candidate_release_group and candidate_release_group != release_group):
                return album
        return None

    def release_group_candidates(self, release_group: str, *, identity_only: bool = False) -> list[Album]:
        # Match padded legacy IDs and let tracking avoid decoding unrelated JSON.
        stored_group = func.lower(func.trim(Album.release_group_mbid, " \t\r\n\v\f"))
        query = select(Album).where(stored_group == release_group)
        if identity_only:
            query = query.options(load_only(*TRACKING_IDENTITY_COLUMNS))
        return list(self.session.scalars(query))

    def normalized_candidates(self, identity: str, *, include_legacy: bool = False) -> list[Album]:
        """Find name matches and optionally derive identities for older rows."""
        predicate = Album.normalized_identity == identity
        if include_legacy:
            legacy_ids = self._legacy_album_ids_by_identity().get(identity)
            if legacy_ids:
                predicate |= Album.id.in_(legacy_ids)
        query = select(Album).where(predicate)
        if include_legacy:
            query = query.options(load_only(*TRACKING_IDENTITY_COLUMNS))
        return list(self.session.scalars(query))

    def tracking_memberships(self, user_id: int) -> dict[str, TrackingMembership]:
        """Capture every membership for rechecks and mark safe enrichment shortcuts."""
        competing_album = aliased(Album)
        has_competitor = select(competing_album.id).where(
            competing_album.id != Album.id,
            competing_album.normalized_identity == Album.normalized_identity,
            competing_album.normalized_identity != "",
        ).exists()
        records = self.session.execute(
            select(
                Album.id, Album.album_key, Album.artist, Album.name, Album.normalized_identity,
                Album.release_group_mbid, has_competitor,
            ).join(UserAlbum).where(UserAlbum.user_id == user_id)
        ).all()
        legacy_ids = self._legacy_album_ids_by_identity()
        memberships = {}
        for album_id, key, artist, title, stored_identity, release_group, competing in records:
            identity = normalized_artist_title_identity(artist, title)
            ambiguous = competing or bool(legacy_ids.get(identity, set()) - {album_id})
            if not ambiguous and not stored_identity and self.session.scalar(
                select(competing_album.id).where(competing_album.normalized_identity == identity).limit(1)
            ) is not None:
                ambiguous = True
            memberships[key] = TrackingMembership(
                album_id, identity, release_group_identity(release_group),
                can_skip_enrichment=not ambiguous and (not stored_identity or stored_identity == identity),
            )
        return memberships

    def _legacy_album_ids_by_identity(self) -> dict[str, set[int]]:
        rows = self.session.execute(
            select(Album.id, Album.artist, Album.name)
            .where(or_(Album.normalized_identity.is_(None), Album.normalized_identity == ""))
        )
        by_identity = defaultdict(set)
        for album_id, artist, title in rows:
            by_identity[normalized_artist_title_identity(artist, title)].add(album_id)
        return by_identity

    def stage_create(self, record: dict[str, Any], *, key: str) -> Album:
        """Stage a new row at an already selected display key and obtain its ID."""
        album = Album()
        self.session.add(album)
        self._apply_checked_record(album, record, key)
        self.session.flush()
        return album

    def enrich_or_create(
        self, record: dict[str, Any], resolved_album: Album | None, *, key: str,
    ) -> Album:
        """Stage enrichment or insert an album and obtain its ID."""
        if resolved_album is None:
            return self.stage_create(record, key=self._new_key(record, key))
        else:
            album = resolved_album
            if album.id is None:
                self._apply_checked_record(album, record, key)
            else:
                self.enrich(album, record)

        if album.id is None:
            self.session.flush()
        return album

    def _new_key(self, record: dict[str, Any], key: str) -> str:
        if self.find_by_key(key) is None:
            return key
        release_group = release_group_identity(record.get("release_group_mbid"))
        return f"{key} [{release_group[:8]}]" if release_group else key

    def enrich(self, album: Album, incoming: dict[str, Any], *, only_missing: bool = False) -> None:
        merged = catalog_record(album)
        incoming = {key: value for key, value in incoming.items() if value not in _EMPTY_METADATA_VALUES}
        if only_missing:
            protected_fields = {key for key, value in merged.items() if value not in _EMPTY_METADATA_VALUES}
            if protected_fields.intersection(_ARTWORK_URL_FIELDS):
                protected_fields.update(_ARTWORK_URL_FIELDS)
            # Fill date precision only when the incoming date confirms every stored component.
            if not incoming.get("release_year") or any(
                incoming.get(field) != merged[field]
                for field in protected_fields.intersection(_RELEASE_DATE_FIELDS)
            ):
                protected_fields.update(_RELEASE_DATE_FIELDS)
            incoming = {key: value for key, value in incoming.items() if key not in protected_fields}
            if not incoming:
                return
            merged = preserve_manual_input_identity(album, merged)
        merged.update(incoming)
        # A source spelling cannot replace an established display identity.
        merged["artist"] = album.artist
        merged["name"] = album.name
        merged["source"] = album.source
        merged["entry_source"] = album.entry_source
        if incoming.get("image_url"):
            merged["image_url"] = incoming["image_url"]
            merged["remote_image_url"] = incoming.get("remote_image_url") or incoming["image_url"]
        _, normalized = normalize_album_record(merged)
        self._apply_checked_record(album, normalized, album.album_key)

    def replace_record(self, album: Album, record: dict[str, Any]) -> None:
        key, normalized = normalize_catalog_replacement(album, record)
        self._apply_checked_record(album, normalized, key)

    def _apply_checked_record(self, album: Album, record: dict[str, Any], key: str) -> None:
        existing_id = self.id_for_key(key)
        if existing_id is not None and existing_id != album.id:
            raise ValueError(f"Album key already exists: {key}")
        apply_catalog_fields(album, record, key)

    def artwork_inventory(self, *, existing_only: bool = False) -> list[dict[str, Any]]:
        query = select(*_ARTWORK_COLUMNS)
        if existing_only:
            query = query.where(Album.local_image_path.is_not(None), Album.local_image_path != "")
        return self._artwork_rows(query)

    def artwork_backfill_candidates(
        self, *, ids: list[int] | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if ids is not None:
            unique_ids = list(dict.fromkeys(ids))
            rows = []
            for start in range(0, len(unique_ids), _ARTWORK_ID_BATCH_SIZE):
                batch = unique_ids[start : start + _ARTWORK_ID_BATCH_SIZE]
                query = select(*_ARTWORK_COLUMNS).where(Album.id.in_(batch))
                rows.extend(self._artwork_rows(query if limit is None else query.limit(limit)))
            rows.sort(key=lambda row: row["album_key"])
            return rows if limit is None or limit < 0 else rows[:limit]
        query = select(*_ARTWORK_COLUMNS).where(
            ((Album.release_mbid.is_not(None)) & (Album.release_mbid != ""))
            | ((Album.release_group_mbid.is_not(None)) & (Album.release_group_mbid != "")),
            (Album.image_url.is_(None)) | (Album.image_url == ""),
            (Album.remote_image_url.is_(None)) | (Album.remote_image_url == ""),
        )
        if limit is not None:
            query = query.limit(limit)
        return self._artwork_rows(query)

    def _artwork_rows(self, query) -> list[dict[str, Any]]:
        return [dict(row) for row in self.session.execute(query.order_by(Album.album_key)).mappings()]

    def stage_artwork(
        self, snapshot: dict[str, Any], *, remote_url: str | None, local_path: str | None,
    ) -> bool:
        """Stage artwork only if the catalog still matches the selection snapshot."""
        values = {}
        if remote_url is not None:
            values.update(image_url=remote_url, remote_image_url=remote_url)
        if local_path is not None:
            values["local_image_path"] = local_path
        result = self.session.execute(
            update(Album)
            .where(
                Album.id == snapshot["id"],
                *(column == snapshot[column.key] for column in _ARTWORK_GUARD_COLUMNS),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def delete_albums_without_memberships(self, candidate_ids: list[int]) -> int:
        if not candidate_ids:
            return 0
        album_ids = list(self.session.scalars(
            select(Album.id)
            .where(Album.id.in_(candidate_ids))
            .outerjoin(UserAlbum, UserAlbum.album_id == Album.id)
            .group_by(Album.id)
            .having(func.count(UserAlbum.id) == 0)
        ))
        if album_ids:
            self.session.execute(delete(AlbumListen).where(AlbumListen.album_id.in_(album_ids)))
        return self._delete_albums(album_ids)

    def delete_albums_without_listens_or_memberships(self, candidate_ids: list[int]) -> int:
        """Stage deletion of eligible albums from an import cleanup batch."""
        if not candidate_ids:
            return 0
        album_ids = list(self.session.scalars(
            select(Album.id).where(
                Album.id.in_(candidate_ids),
                ~select(UserAlbum.id).where(UserAlbum.album_id == Album.id).exists(),
                ~select(AlbumListen.id).where(AlbumListen.album_id == Album.id).exists(),
            )
        ))
        return self._delete_albums(album_ids)

    def _delete_albums(self, album_ids: list[int]) -> int:
        if not album_ids:
            return 0
        self.session.execute(delete(AlbumCreditFact).where(AlbumCreditFact.album_id.in_(album_ids)))
        result = self.session.execute(delete(Album).where(Album.id.in_(album_ids)))
        return int(result.rowcount or 0)


def normalize_catalog_replacement(album: Album, record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Keep the stored key when a replacement retains the artist and title."""
    key, normalized = normalize_album_record(record)
    if (normalized["artist"], normalized["name"]) == (album.artist, album.name):
        key = album.album_key
    return key, normalized


def apply_catalog_fields(album: Album, record: dict[str, Any], key: str) -> None:
    """Stage assignments for a normalized record after the caller's collision policy."""
    album.album_key = key
    album.artist = record["artist"]
    album.name = record["name"]
    album.normalized_identity = _normalized_identity(record)
    album.artist_mbid = record.get("artist_mbid")
    album.release_group_mbid = record.get("release_group_mbid")
    album.release_mbid = record.get("release_mbid")
    album.label = record.get("label")
    album.release_year = record.get("release_year")
    album.release_month = record.get("release_month")
    album.release_day = record.get("release_day")
    album.image_url = record.get("image_url")
    album.remote_image_url = record.get("remote_image_url") or album.image_url
    if "local_image_path" in record:
        album.local_image_path = record.get("local_image_path")
    album.source = record.get("source") or "unknown"
    album.entry_source = normalize_entry_source(record.get("entry_source") or record.get("source"))
    album.metadata_json = stored_metadata(record)


def preserve_manual_input_identity(album: Album, record: dict[str, Any]) -> dict[str, Any]:
    identity = read_metadata(album).get("_manual_input_identity")
    if not identity or record.get("_manual_input_identity"):
        return record
    return {**record, "_manual_input_identity": identity}


def credit_source_signature(album: Album) -> tuple[Any, Any, Any]:
    return album.artist, album.artist_mbid, read_metadata(album)


def _normalized_identity(record: dict[str, Any]) -> str:
    return normalized_artist_title_identity(record.get("artist"), record.get("name"))
