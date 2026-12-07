import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.app.services.artwork.maintenance import cache_catalog_artwork
from tests.database_helpers import create_schema, ensure_test_profile, seed_album_state, fixture_mbid
from backend.app.database.models.listening import ListeningAlbum as Album
from backend.app.database.repositories.artwork_repository import ArtworkRepository
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.services.listening.plays import utc_us
from backend.app.services.artwork.cache import (
    MAX_ARTWORK_BYTES,
    ArtworkCacheService,
    download_url,
)


def image_bytes(format="JPEG", size=(900, 900)):
    output = BytesIO()
    Image.new("RGB", size, color=(40, 80, 120)).save(output, format=format)
    return output.getvalue()


def sample_album_state():
    return {
        "last_checked": None,
        "albums_in_progress": {},
        "completed_albums": {
            "Artist - Album": {
                "artist": "Artist",
                "name": "Album",
                "release_group_mbid": fixture_mbid("release-group-mbid"),
                "image_url": "https://example.test/cover.jpg",
                "source": "musicbrainz",
                "listen_history": ["2026-04-18T15:45:00.000Z"],
            }
        },
        "most_recently_listened": ["Artist - Album"],
    }


class ArtworkCacheServiceTests(unittest.TestCase):
    def _repository(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        session = session_factory()
        user = ensure_test_profile(session, slug="sample-profile")
        seed_album_state(session, user, sample_album_state())
        return session, ArtworkRepository(session)

    def test_successful_download_updates_local_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (image_bytes(size=(300, 500)), "image/jpeg"),
            )

            try:
                results = cache_catalog_artwork(repository, service)
                loaded = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile").id).load(as_of_us=utc_us(), include_private=True)
                album = next(iter(loaded["completed_albums"].values()))
                output_path = Path(temp_dir) / album["local_image_path"]

                self.assertEqual(len(results), 1)
                self.assertTrue(results[0].cached)
                self.assertRegex(
                    album["local_image_path"],
                    rf"^artwork/{fixture_mbid('release-group-mbid')}-sha256-[0-9a-f]{{12}}\.jpg$",
                )
                self.assertTrue(output_path.exists())
                for width in (240, 640):
                    variant_path = output_path.with_name(
                        f"{output_path.stem}-{width}.webp"
                    )
                    self.assertTrue(variant_path.exists())
                    with Image.open(variant_path) as variant:
                        self.assertEqual(variant.format, "WEBP")
                        self.assertEqual(variant.size, (width, width))
            finally:
                session.close()

    def test_existing_local_file_is_reused_without_downloading(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            artwork_path = media_dir / "artwork" / f"{fixture_mbid('release-group-mbid')}.jpg"
            artwork_path.parent.mkdir(parents=True)
            artwork_path.write_bytes(image_bytes())

            def fail_if_called(url):
                raise AssertionError("downloader should not be called")

            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=fail_if_called,
            )

            try:
                results = cache_catalog_artwork(repository, service)
                loaded = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile").id).load(as_of_us=utc_us(), include_private=True)
                album = next(iter(loaded["completed_albums"].values()))

                self.assertTrue(results[0].cached)
                self.assertRegex(
                    album["local_image_path"],
                    rf"^artwork/{fixture_mbid('release-group-mbid')}-sha256-[0-9a-f]{{12}}\.jpg$",
                )
                optimized_path = media_dir / album["local_image_path"]
                self.assertTrue(optimized_path.exists())
                self.assertTrue(
                    optimized_path.with_name(f"{optimized_path.stem}-240.webp").exists()
                )
            finally:
                session.close()

    def test_existing_only_optimizes_local_artwork_without_remote_downloads(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            media_dir = Path(temp_dir)
            artwork_path = media_dir / "artwork" / f"{fixture_mbid('release-group-mbid')}.jpg"
            artwork_path.parent.mkdir(parents=True)
            artwork_path.write_bytes(image_bytes())

            session, repository = self._repository(temp_dir)
            album = session.scalars(select(Album)).one()
            album.image_url = None
            album.remote_image_url = None
            album.local_image_path = f"artwork/{fixture_mbid('release-group-mbid')}.jpg"
            session.commit()

            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (_ for _ in ()).throw(
                    AssertionError("downloader should not be called")
                ),
            )

            try:
                results = cache_catalog_artwork(repository, service, existing_only=True)
                optimized_path = media_dir / results[0].local_image_path
                variant_path = optimized_path.with_name(
                    f"{optimized_path.stem}-240.webp"
                )
                initial_mtime = variant_path.stat().st_mtime_ns

                repeated_results = cache_catalog_artwork(repository, service, existing_only=True)
                repeated_mtime = variant_path.stat().st_mtime_ns
            finally:
                session.close()

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].optimized)
        self.assertIn("-sha256-", results[0].local_image_path)
        self.assertEqual(len(repeated_results), 1)
        self.assertEqual(repeated_mtime, initial_mtime)

    def test_existing_only_skips_remote_artwork_without_a_local_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (_ for _ in ()).throw(
                    AssertionError("downloader should not be called")
                ),
            )

            try:
                results = cache_catalog_artwork(repository, service, existing_only=True)
            finally:
                session.close()

        self.assertEqual(results, [])

    def test_failed_download_preserves_remote_url_and_local_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (_ for _ in ()).throw(OSError("network down")),
            )

            try:
                results = cache_catalog_artwork(repository, service)
                loaded = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile").id).load(as_of_us=utc_us(), include_private=True)
            finally:
                session.close()

            album = next(iter(loaded["completed_albums"].values()))

        self.assertFalse(results[0].cached)
        self.assertEqual(album["remote_image_url"], "https://example.test/cover.jpg")
        self.assertEqual(album["image_url"], "https://example.test/cover.jpg")
        self.assertIsNone(album["local_image_path"])

    def test_cache_uses_album_id_when_musicbrainz_ids_are_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            try:
                album = session.scalars(
                    select(Album).where(Album.album_key == "Artist - Album")
                ).one()
                # Exercise an unresolved owner-private album; shared identity is immutable.
                from backend.app.database.repositories.listening.transaction import listening_write
                from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
                from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
                user_id = ensure_test_profile(session, slug="sample-profile").id
                session.rollback()
                with listening_write(session):
                    private = ListeningCatalogRepository(session).create(artist="Private", name="Album", album_key="Private - Album", user_id=user_id)
                    private.image_url = private.remote_image_url = "https://example.test/cover.jpg"
                    ListeningLibraryRepository(session, user_id).ensure(private.id, now_us=utc_us(), origin={"kind": "manual"})
                    private_id = private.id

                service = ArtworkCacheService(
                    media_dir=temp_dir,
                    downloader=lambda url: (image_bytes(format="PNG"), "image/png"),
                )
                results = cache_catalog_artwork(repository, service)
                loaded = AlbumStateRepository(session, user_id).load(as_of_us=utc_us(), include_private=True)
            finally:
                session.close()

            album = loaded["completed_albums"][str(private_id)]

        self.assertTrue(any(result.cached for result in results))
        self.assertRegex(
            album["local_image_path"],
            r"^artwork/album-\d+-sha256-[0-9a-f]{12}\.png$",
        )

    def test_invalid_download_is_not_cached(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (b"not-an-image", "image/jpeg"),
            )

            try:
                results = cache_catalog_artwork(repository, service)
                loaded = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile").id).load(as_of_us=utc_us(), include_private=True)
            finally:
                session.close()

        self.assertFalse(results[0].cached)
        self.assertEqual(
            results[0].error,
            "Downloaded artwork was not a valid image.",
        )
        self.assertIsNone(
            next(iter(loaded["completed_albums"].values()))["local_image_path"]
        )

    def test_oversized_image_dimensions_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkCacheService(
                media_dir=temp_dir,
                downloader=lambda url: (image_bytes(size=(20, 20)), "image/jpeg"),
            )

            try:
                with patch(
                    "backend.app.services.artwork.cache.MAX_ARTWORK_PIXELS",
                    100,
                ):
                    results = cache_catalog_artwork(repository, service)
            finally:
                session.close()

        self.assertFalse(results[0].cached)
        self.assertEqual(
            results[0].error,
            "Downloaded artwork was not a valid image.",
        )

    def test_download_rejects_declared_content_over_byte_limit(self):
        class OversizedResponse:
            headers = {
                "Content-Type": "image/jpeg",
                "Content-Length": str(MAX_ARTWORK_BYTES + 1),
            }

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch(
            "backend.app.services.artwork.cache.urlopen",
            return_value=OversizedResponse(),
        ):
            with self.assertRaisesRegex(ValueError, "size limit"):
                download_url("https://example.test/cover.jpg")


if __name__ == "__main__":
    unittest.main()
