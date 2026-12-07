"""Cache catalog covers and apply guarded artwork updates."""

from dataclasses import replace

from backend.app.database.repositories.artwork_repository import ArtworkRepository

from .cache import ArtworkCacheResult, ArtworkCacheService


ARTWORK_CHANGED = "Album artwork or identity changed while this work was in progress."


def cache_catalog_artwork(
    catalog: ArtworkRepository, cache: ArtworkCacheService, *, existing_only: bool = False,
) -> list[ArtworkCacheResult]:
    with catalog.session.begin():
        albums = catalog.artwork_inventory(existing_only=existing_only)

    results = []
    for album in albums:
        if existing_only and not cache.has_local_file(album["local_image_path"]):
            continue
        result = cache.cache_album_artwork(album, allow_download=not existing_only)
        if result.optimized and not apply_artwork(catalog, album, local_path=result.local_image_path):
            result = replace(result, cached=False, optimized=False, local_image_path=None, error=ARTWORK_CHANGED)
        results.append(result)
    return results


def apply_artwork(
    catalog: ArtworkRepository, album: dict, *, remote_url: str | None = None, local_path: str | None = None,
) -> bool:
    if local_path == album["local_image_path"]:
        local_path = None
    if remote_url is None and local_path is None:
        return True
    with catalog.session.begin():
        return catalog.stage_artwork(album, remote_url=remote_url, local_path=local_path)
