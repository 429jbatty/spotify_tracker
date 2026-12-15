"""Verify refresh fences, conflict handling and stable operator selection."""

from contextlib import ExitStack
from unittest.mock import patch

from backend.app.clients import musicbrainz as mb
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.plays import utc_us
from backend.app.services.metadata import entrypoints
from tests.authorization_fixture import AuthorizationFixture
from tests.database_helpers import stage_shared_album
from tests.test_listening_resolution import GROUP, OTHER_GROUP, STANDARD, release, release_group


class MetadataRefreshTests(AuthorizationFixture):
    def setUp(self):
        super().setUp()
        self._refresh_contexts = ExitStack()
        self.addCleanup(self._refresh_contexts.close)

    def _seed(self, *, name="Record", group=GROUP):
        with self.sessions() as session, listening_write(session):
            album = stage_shared_album(session, artist="Artist", name=name, group_mbid=group,
                                       release_year=1984, metadata_json={"primary_type": "Album"})
            session.flush()
            library = ListeningLibraryRepository(session, self.listener_id)
            library.manual_listen(album.id, listened_at_us=utc_us(), now_us=utc_us())
            membership = library.membership(album.id)
            membership.rating, membership.notes = 9, "Owned notes"
            return album.id

    def _refresh(self, album_id, spotify_url=None):
        return self.client.post(f"/api/users/listener/albums/{album_id}/refresh-metadata",
                                headers=self.listener_headers, json={"spotify_url": spotify_url})

    def _provider(self, *, title="Canonical", release_data=None):
        snapshot = release_data or release(title=title)
        if release_data is None:
            snapshot["cover-art-archive"] = {"front": True}
        self._refresh_contexts.enter_context(patch.object(mb, "album_group", return_value=release_group(title=title)))
        self._refresh_contexts.enter_context(patch.object(mb, "album_releases", return_value=mb.Page((snapshot,), True)))
        return self._refresh_contexts.enter_context(patch.object(mb, "album_release", return_value=snapshot))

    def test_ordinary_refresh_preserves_history_and_feedback_and_updates_reference(self):
        album_id = self._seed()
        self._provider()
        response = self._refresh(album_id)
        self.assertEqual(response.status_code, 200, response.text)
        album = response.json()
        self.assertEqual((album["id"], album["name"], album["release_mbid"]), (album_id, "Canonical", STANDARD))
        self.assertEqual((album["rating"], album["notes"]), (9, "Owned notes"))
        self.assertEqual(len(album["listens"]), 1)
        self.assertEqual(album["image_url"], f"https://coverartarchive.org/release/{STANDARD}/front-500")

    def _create_private_album(self):
        with patch("backend.app.services.library.entrypoints.prepare_manual_metadata", return_value=None):
            response = self.client.post("/api/users/listener/albums", headers=self.listener_headers, json={
                "artist": "Artist", "name": "Record", "listen_date": "2025-02-01",
            })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_private_refresh_distinguishes_incomplete_lookup_from_no_unique_match(self):
        created = self._create_private_album()
        self.assertIsNone(created["release_group_mbid"])
        self.assertEqual(len(created["listens"]), 1)
        with patch("backend.app.services.metadata.refresh.find_manual_metadata",
                   side_effect=[mb.MetadataUnavailable("secret-url"), None]):
            incomplete = self._refresh(created["id"])
            unmatched = self._refresh(created["id"])

        self.assertEqual(incomplete.status_code, 502)
        self.assertEqual(incomplete.json()["detail"],
                         "Couldn’t complete the MusicBrainz lookup. Your album and listens are unchanged. Try again later.")
        self.assertEqual(unmatched.status_code, 502)
        self.assertEqual(unmatched.json()["detail"],
                         "No unique MusicBrainz match found. Check the artist and album title.")
        with self.sessions() as session:
            self.assertIsNone(session.get(ListeningAlbum, created["id"]).release_group_mbid)
            self.assertEqual(session.get(ListeningAlbumListen, created["listens"][0]["id"]).album_id, created["id"])

    def test_conflicting_refresh_preserves_a_private_album_and_its_listens(self):
        created = self._create_private_album()
        existing = self._seed()
        self._refresh_contexts.enter_context(patch.object(entrypoints, "require_operator_profile", wraps=entrypoints.require_operator_profile))
        with patch("backend.app.services.metadata.refresh.find_manual_metadata",
                   return_value=(release_group(), None, None)):
            response = self._refresh(created["id"])
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            private = session.get(ListeningAlbum, created["id"])
            self.assertEqual(private.owner_user_id, self.listener_id)
            self.assertIsNone(private.release_group_mbid)
            self.assertEqual(session.get(ListeningAlbum, existing).release_group_mbid, GROUP)
            self.assertEqual(session.get(ListeningAlbumListen, created["listens"][0]["id"]).album_id, private.id)

    def test_authority_change_during_network_lookup_discards_metadata(self):
        album_id = self._seed()
        remote = self._provider()
        def revoke_then_return(_release_id):
            self.unbind_listener()
            return release()
        remote.side_effect = revoke_then_return
        response = self._refresh(album_id)
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            album = session.get(ListeningAlbum, album_id)
            self.assertEqual((album.name, album.release_mbid), ("Record", None))

    def test_operator_requires_album_id_for_ambiguous_title(self):
        first = self._seed()
        second = self._seed(group=OTHER_GROUP)
        with self.sessions() as session:
            profile = entrypoints.pin_operator_profile(session, "listener")
            with self.assertRaisesRegex(ValueError, "Multiple albums"):
                entrypoints.select_operator_album(session, profile, artist="Artist", title="Record")
            for album_id in (first, second):
                selection = entrypoints.select_operator_album(session, profile, album_id=album_id)
                self.assertEqual(selection.target.album_id, album_id)
            with self.assertRaises(KeyError):
                entrypoints.select_operator_album(session, profile, album_id=9999)
