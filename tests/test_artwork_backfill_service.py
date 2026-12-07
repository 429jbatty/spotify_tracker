import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import musicbrainzngs
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema, ensure_test_profile, seed_album_state, fixture_mbid
from backend.app.database.models.listening import ListeningAlbum as Album
from backend.app.database.repositories.artwork_repository import ArtworkRepository
from backend.app.services.artwork.backfill import ArtworkBackfillService
from backend.app.services.artwork.cache import ArtworkCacheResult


def album_state(**overrides):
    album = {
        "artist": "Artist",
        "name": "Album",
        "release_mbid": fixture_mbid("release-mbid"),
        "release_group_mbid": fixture_mbid("release-group-mbid"),
        "source": "musicbrainz",
        "listen_history": ["2026-04-18T15:45:00.000Z"],
    }
    album.update(overrides)
    return {
        "last_checked": None,
        "albums_in_progress": {},
        "completed_albums": {"Artist - Album": album},
        "most_recently_listened": ["Artist - Album"],
    }


class FakeCacheService:
    def __init__(self, cached=True, local_image_path="artwork/release-mbid.jpg", error=None):
        self.cached = cached
        self.local_image_path = local_image_path
        self.error = error
        self.calls = []

    def cache_album_artwork(self, album):
        self.calls.append(album)
        return ArtworkCacheResult(
            album_id=album["id"], album_key=album["album_key"],
            cached=self.cached, local_image_path=self.local_image_path,
            error=self.error, optimized=self.cached and not self.error,
        )


class ArtworkBackfillServiceTests(unittest.TestCase):
    def _repository(self, temp_dir, state=None):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        session = session_factory()
        user = ensure_test_profile(session, slug="sample-profile")
        if state and next(iter(state["completed_albums"].values())).get("release_group_mbid") is None:
            from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
            from backend.app.database.repositories.listening.transaction import listening_write
            session.commit()
            with listening_write(session):
                ListeningCatalogRepository(session).create(artist="Artist", name="Album", album_key="Artist - Album", user_id=user.id)
        else:
            seed_album_state(session, user, state or album_state())
        return session, ArtworkRepository(session)

    def test_dry_run_finds_artwork_without_writing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cover_art_lookup=lambda release_id, group_id: "https://example.test/art.jpg",
            )

            try:
                summary, results = service.backfill_missing_artwork(repository)
                album = session.scalars(select(Album)).one()
            finally:
                session.close()

        self.assertEqual(summary.dry_run_updates, 1)
        self.assertEqual(results[0].status, "dry_run_update")
        self.assertIsNone(album.image_url)
        self.assertIsNone(album.remote_image_url)

    def test_apply_updates_remote_fields_and_local_cache_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            cache_service = FakeCacheService()
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cover_art_lookup=lambda release_id, group_id: "https://example.test/art.jpg",
                cache_service=cache_service,
            )

            try:
                summary, results = service.backfill_missing_artwork(repository, apply=True)
                album = session.scalars(select(Album)).one()
            finally:
                session.close()

        self.assertEqual(summary.updated, 1)
        self.assertEqual(summary.cached, 1)
        self.assertEqual(results[0].status, "updated")
        self.assertEqual(album.image_url, "https://example.test/art.jpg")
        self.assertEqual(album.remote_image_url, "https://example.test/art.jpg")
        self.assertEqual(album.local_image_path, "artwork/release-mbid.jpg")
        self.assertEqual(cache_service.calls[0]["remote_image_url"], "https://example.test/art.jpg")

    def test_release_group_fallback_is_supported_when_release_id_is_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(
                temp_dir,
                album_state(release_mbid=None, release_group_mbid=fixture_mbid("group-only")),
            )
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cache_service=FakeCacheService(),
            )

            with (
                session,
                patch("backend.app.clients.musicbrainz._rate_limited_request"),
                patch.object(musicbrainzngs, "get_image_list") as release,
                patch.object(musicbrainzngs, "get_release_group_image_list", return_value={
                    "images": [{"image": "https://example.test/group.jpg"}],
                }) as group,
            ):
                summary, _ = service.backfill_missing_artwork(repository, apply=True)
                album = session.scalars(select(Album)).one()

        self.assertEqual(summary.updated, 1)
        release.assert_not_called()
        group.assert_called_once_with(fixture_mbid("group-only"))
        self.assertEqual(album.image_url, "https://example.test/group.jpg")

    def test_release_miss_can_still_update_from_release_group_lookup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cache_service=FakeCacheService(),
            )
            with (
                session,
                patch("backend.app.clients.musicbrainz._rate_limited_request"),
                patch.object(musicbrainzngs, "get_image_list", return_value={}) as release,
                patch.object(musicbrainzngs, "get_release_group_image_list", return_value={
                    "images": [{"image": "http://example.test/group-fallback.jpg"}],
                }) as group,
            ):
                summary, _ = service.backfill_missing_artwork(repository, apply=True)
                album = session.scalars(select(Album)).one()

        self.assertEqual(summary.updated, 1)
        release.assert_called_once_with(fixture_mbid("release-mbid"))
        group.assert_called_once_with(fixture_mbid("release-group-mbid"))
        self.assertEqual(album.image_url, "https://example.test/group-fallback.jpg")

    def test_existing_artwork_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(
                temp_dir,
                album_state(image_url="https://example.test/existing.jpg"),
            )
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cover_art_lookup=lambda release_id, group_id: "https://example.test/new.jpg",
            )

            try:
                album_id = session.scalars(select(Album.id)).one()
                session.rollback()
                summary, results = service.backfill_missing_artwork(
                    repository,
                    apply=True,
                    album_ids=[album_id],
                )
                album = session.scalars(select(Album)).one()
            finally:
                session.close()

        self.assertEqual(summary.skipped, 1)
        self.assertEqual(results[0].status, "skipped")
        self.assertEqual(album.image_url, "https://example.test/existing.jpg")

    def test_missing_musicbrainz_ids_are_skipped(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(
                temp_dir,
                album_state(release_mbid=None, release_group_mbid=None),
            )
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cover_art_lookup=lambda release_id, group_id: "https://example.test/new.jpg",
            )

            try:
                album_id = session.scalars(select(Album.id)).one()
                session.rollback()
                summary, results = service.backfill_missing_artwork(
                    repository,
                    apply=True,
                    album_ids=[album_id],
                )
            finally:
                session.close()

        self.assertEqual(summary.skipped, 1)
        self.assertEqual(results[0].status, "skipped")

    def test_lookup_failure_does_not_clear_existing_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, repository = self._repository(temp_dir)
            service = ArtworkBackfillService(
                media_dir=temp_dir,
                cover_art_lookup=lambda release_id, group_id: (_ for _ in ()).throw(
                    RuntimeError("network down")
                ),
            )

            try:
                summary, results = service.backfill_missing_artwork(repository, apply=True)
                album = session.scalars(select(Album)).one()
            finally:
                session.close()

        self.assertEqual(summary.failed, 1)
        self.assertEqual(results[0].status, "failed")
        self.assertIsNone(album.image_url)
        self.assertIsNone(album.remote_image_url)

    def test_stale_results_cannot_overwrite_new_url_release_or_local_path(self):
        overrides = {
            "remote_image_url": "https://example.test/newer.jpg",
            "release_mbid": fixture_mbid("newer-release"),
            "local_image_path": "artwork/newer.jpg",
        }
        for field, value in overrides.items():
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temp_dir:
                session, catalog = self._repository(temp_dir)
                with session:
                    def lookup(*_):
                        self.assertFalse(session.in_transaction())
                        with sessionmaker(bind=session.bind).begin() as other:
                            album = other.scalars(select(Album)).one()
                            setattr(album, field, value)
                        return "https://example.test/stale.jpg"

                    service = ArtworkBackfillService(media_dir=temp_dir, cover_art_lookup=lookup)
                    summary, results = service.backfill_missing_artwork(catalog, apply=True, cache_local=False)
                    album = session.scalars(select(Album)).one()
                    self.assertEqual(getattr(album, field), value)
                    self.assertIsNone(album.image_url)
                    self.assertEqual((summary.updated, summary.skipped), (0, 1))
                    self.assertEqual(results[0].status, "skipped")

    def test_cache_failure_saves_remote_url_without_overwriting_unrelated_edit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, catalog = self._repository(temp_dir)
            with session:
                url = "https://example.test/available.jpg"
                cache = FakeCacheService(cached=False, error="Cache unavailable")

                def fail_cache(album):
                    self.assertFalse(session.in_transaction())
                    with sessionmaker(bind=session.bind).begin() as other:
                        other.scalars(select(Album)).one().label = "New label"
                    return cache.cache_album_artwork(album)

                service = ArtworkBackfillService(
                    media_dir=temp_dir, cover_art_lookup=lambda *_: url,
                    cache_service=Mock(cache_album_artwork=fail_cache),
                )
                summary, results = service.backfill_missing_artwork(catalog, apply=True)
                album = session.scalars(select(Album)).one()
                self.assertEqual((album.image_url, album.remote_image_url, album.local_image_path), (url, url, None))
                self.assertEqual(album.label, "New label")
                self.assertEqual((summary.updated, summary.cache_failed), (1, 1))
                self.assertEqual(results[0].status, "updated_cache_failed")

    def test_exhausted_release_lookup_stops_without_release_group_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session, catalog = self._repository(temp_dir)
            with (
                session,
                patch("backend.app.clients.musicbrainz._rate_limited_request"),
                patch("backend.app.clients.musicbrainz.time.sleep"),
                patch.object(musicbrainzngs, "get_image_list", side_effect=musicbrainzngs.NetworkError("offline")),
                patch.object(musicbrainzngs, "get_release_group_image_list") as fallback,
            ):
                summary, _ = ArtworkBackfillService(media_dir=temp_dir).backfill_missing_artwork(catalog)

        self.assertEqual(summary.failed, 1)
        fallback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
