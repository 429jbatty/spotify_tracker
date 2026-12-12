"""Exercise the three acquisition entry points on the migrated SQLite schema."""

import asyncio
from collections import Counter
from io import BytesIO
import traceback
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid5
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from structlog.testing import capture_logs

from backend.app.authorization import AuthorizedProfile, ProfileAuthorityChanged
from backend.app.clients import spotify_catalog
from backend.app.clients.spotify_catalog import SpotifyCatalogTrack, SpotifyCatalogUnavailable
from backend.app.database.migrations.listening_v1.policy import native_spotify
from backend.app.database.models.listening import IngestionSource, ListeningAlbumListen, SongEvent, SubmittedMetadata
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app import dependencies
from backend.app.routers import imports, spotify
from backend.app.schemas import ImportPreviewRequest
from backend.app.services import spotify_oauth_service
from backend.app.services.imports import entrypoints, lastfm, spotify_source
from backend.app.clients import lastfm as lastfm_client
from backend.app.clients.lastfm import LastfmFetchResult, _lastfm_from_timestamp
from backend.app.services.listening.plays import iso_time, utc_us, validate_play
from backend.app.services.listening.adapters.spotify import prepare_zip_play
from backend.app.services.tracking import entrypoints as poll_jobs, spotify as workflow
from backend.app.services.tracking.entrypoints import poll_connections
from backend.app.services.tracking.spotify import sync_owned_spotify
from backend.app.services.tracking.spotify import TrackingConflict, TrackingFailed
from tests.listening_persistence_fixture import ListeningPersistenceFixture


STAMP = "2026-01-02T12:00:00Z"
LASTFM_TIME = "1767355200"


class Interrupted(BaseException):
    """Simulate a process exit without running ordinary error handlers."""


def scrobble(name, timestamp=LASTFM_TIME, **fields):
    return {"name": name, "artist": {"#text": "Artist", "mbid": ""}, "date": {"uts": timestamp}, **fields}


def zip_play(name, **fields):
    return {
        "ts": STAMP, "ms_played": 50_000, "spotify_track_uri": "spotify:track:abc123",
        "master_metadata_track_name": name, "master_metadata_album_artist_name": "Artist", **fields,
    }


def poll_play(name, spotify_id="abc123", when=STAMP):
    return {
        "played_at": when,
        "track": {"id": spotify_id, "name": name, "artists": [{"name": "Artist"}], "duration_ms": 60_000},
    }


class ListeningIngestionFixture(ListeningPersistenceFixture):
    mock_resolution = True

    def setUp(self):
        super().setUp()
        with self.engine.begin() as connection:
            for profile_id in (1, 2):
                connection.exec_driver_sql(
                    "INSERT INTO accounts (id,email,created_at) VALUES (?, ?, ?)",
                    (profile_id, f"fixture-{profile_id}@example.test", STAMP),
                )
                connection.exec_driver_sql(
                    "UPDATE users SET owner_account_id=?, spotify_sync_enabled=1 WHERE id=?",
                    (profile_id, profile_id),
                )
        self.profile = self.owned(1)
        self.addCleanup(patch.stopall)
        patch.object(lastfm, "lastfm_api_key", return_value="fixture-token").start()
        if self.mock_resolution:
            for entrypoint in (entrypoints, workflow, poll_jobs):
                patch.object(entrypoint, "run_due_resolution").start()

    @staticmethod
    def owned(profile_id):
        return AuthorizedProfile(profile_id, str(UUID(int=profile_id)), f"profile-{profile_id}", profile_id)

    def archive(self, rows, *, member="Streaming_History_Audio_2026.json"):
        output = BytesIO()
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            entry = ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0))
            entry.compress_type = ZIP_DEFLATED
            archive.writestr(entry, json.dumps(rows))
        return output.getvalue()

    def queue_zip(self, rows, *, profile=None, member="Streaming_History_Audio_2026.json"):
        profile = profile or self.profile
        artifact = Path(self.temp.name, f"fixture-{len(list(Path(self.temp.name).glob('*.zip')))}.zip")
        artifact.write_bytes(self.archive(rows, member=member))
        result = entrypoints.create_spotify_import_session(
            self.sessions, profile, artifact_path=str(artifact), original_filename="history.zip",
        )
        self.assertEqual(result.status, "queued")
        self.assertNotIn("artifact_path", result.model_dump())
        return result, artifact

    def queue_lastfm(self):
        with self.sessions() as session:
            return entrypoints.commit_import(
                session, self.profile, ImportPreviewRequest(source="lastfm", lastfm_username="Fixture"),
            ).import_session_id

    def run_import(self, receipt):
        with self.sessions() as session:
            return entrypoints.run_import_session(session, receipt)

    def source(self, source_id):
        with self.sessions() as session:
            return session.get(IngestionSource, source_id)

    def events(self):
        with self.sessions() as session:
            return list(session.scalars(select(SongEvent).order_by(SongEvent.id)))

    def connect(self, account="spotify-fixture", token="refresh"):
        with self.sessions() as session, listening_write(session):
            sources = IngestionSourceRepository(session)
            source = sources.connect_polling_account(1, "spotify", account, now_us=utc_us())
            SpotifyCredentialsRepository(session).connect_profile(
                user_id=1, spotify_user_id=account, refresh_token=token, scope=None, connected_at=STAMP,
            )
            return source.id


class ListeningIngestionTests(ListeningIngestionFixture):
    def test_http_entrypoints_use_the_target_writer_and_report_acquisition(self):
        app = FastAPI()
        app.include_router(imports.router)
        app.include_router(spotify.router)
        app.state.session_factory = self.sessions
        app.dependency_overrides[dependencies.owned_profile] = lambda: self.profile
        app.dependency_overrides[dependencies.detached_owned_profile] = lambda: self.profile
        self.connect()
        provider = Mock()
        provider.account_id.return_value = "spotify-fixture"
        provider.fetch_recent_plays.return_value = [poll_play("From Spotify poll")]
        settings = SimpleNamespace(data_dir=self.temp.name, spotify_import_max_zip_bytes=1024 * 1024)
        params = {"source": "lastfm", "lastfm_username": "Fixture"}
        base = "/users/profile-1"
        with TestClient(app) as client, patch.object(imports, "get_settings", return_value=settings), patch.object(
            imports, "_start_import_background_worker", side_effect=imports._run_import_background_worker,
        ), patch.object(lastfm, "fetch_lastfm_recent_tracks",
                        return_value=LastfmFetchResult([scrobble("From Last.fm")], 1)), patch.object(
            workflow, "create_user_spotify_client", return_value=provider,
        ):
            preview = client.post(f"{base}/imports/preview", json=params)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["summary"]["new_event_rows"], 1)
            self.assertEqual(self.events(), [])
            committed = client.post(f"{base}/imports/commit", json=params)
            self.assertEqual(committed.status_code, 200, committed.text)
            upload = client.post(
                f"{base}/imports/spotify/upload",
                files={"file": ("history.zip", self.archive([zip_play("From Spotify ZIP")]), "application/zip")},
            )
            self.assertEqual(upload.status_code, 200, upload.text)
            poll = client.post(f"{base}/spotify/sync")
            self.assertEqual(poll.status_code, 200, poll.text)
            self.assertEqual(poll.json()["accepted_plays"], 1)
            source_id = upload.json()["import_session_id"]
            history = client.get(f"{base}/imports")
            self.assertEqual(history.status_code, 200, history.text)
            selected = next(row for row in history.json() if row["id"] == source_id)
            self.assertEqual(selected["status"], "completed")
            self.assertEqual(selected["zip_member_count"], 1)
            self.assertNotIn("artifact_path", selected)
            logs = client.get(f"{base}/imports/{source_id}/logs")
            self.assertEqual(logs.json()[0]["metadata"]["accepted"], 1)
            self.assertEqual(client.delete(f"{base}/imports/{source_id}").status_code, 404)
        self.assertEqual(len(self.events()), 3)

    def test_incomplete_lastfm_page_fetch_never_persists_part_of_range(self):
        receipt = self.queue_lastfm()
        first = {"recenttracks": {"track": [scrobble("Newest")], "@attr": {"totalPages": "2"}}}
        older = {"recenttracks": {"track": [scrobble("Older", "1767355100")], "@attr": {"totalPages": "2"}}}
        with patch.object(lastfm_client, "_fetch_lastfm_page", side_effect=[
            first, ValueError("Last.fm temporary outage"), first, older,
        ]) as page:
            with self.assertRaisesRegex(ValueError, "temporary outage"):
                self.run_import(receipt)
            self.assertEqual(self.events(), [])
            self.assertEqual(self.run_import(receipt).summary.new_event_rows, 2)
        self.assertEqual([call.kwargs["from_timestamp"] for call in page.call_args_list], [None] * 4)
        self.assertEqual([call.kwargs["page"] for call in page.call_args_list], [1, 2, 1, 2])

    def test_full_poll_page_warns_when_it_may_have_truncated_acquisition(self):
        self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.return_value = [
            poll_play(f"Song {i}", f"track-{i}", when=f"2026-01-02T12:00:00.{i:03d}Z") for i in range(50)
        ]
        with patch.object(workflow, "create_user_spotify_client", return_value=client), capture_logs() as logged:
            sync_owned_spotify(self.profile, open_session=self.sessions)
            sync_owned_spotify(self.profile, open_session=self.sessions)
        warnings = [event for event in logged if event["event"] == "spotify_recent_plays_page_full"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["raw_play_count"], 50)
        self.assertEqual(len(self.events()), 50)

    def test_zip_native_key_and_identity_are_compatible_with_frozen_migration(self):
        raw = zip_play("Été", master_metadata_album_album_name="Album")
        legacy = native_spotify({"raw_payload": json.dumps(raw), "played_at": raw["ts"]})
        parsed = prepare_zip_play(raw, member="audio.json", index=1, now_us=utc_us())
        self.assertEqual(parsed.original.replay_key.hex(), legacy["replay_key"])
        self.assertEqual(validate_play(parsed.candidate(), utc_us()).identity_key().hex(), legacy["identity_key"])

    def test_oauth_callback_connects_verified_source_and_protected_credential_together(self):
        state = "fixture-state"
        with self.sessions() as session:
            SpotifyCredentialsRepository(session).create_oauth_state(
                user_id=1, account_id=1, state_hash=spotify_oauth_service._state_hash(state),
                created_at=iso_time(utc_us()),
            )
        token = {"access_token": "access", "refresh_token": "refresh", "scope": "user-read-recently-played"}
        with self.sessions() as session, patch.object(spotify_oauth_service, "create_spotify_oauth") as oauth, patch.object(
            spotify_oauth_service, "Spotify",
        ) as provider:
            oauth.return_value.get_access_token.return_value = token
            provider.return_value.current_user.return_value = {"id": "verified"}
            self.assertEqual(spotify_oauth_service.connect_user_from_callback(session, code="code", state=state), "profile-1")
        with self.sessions() as session:
            credentials = SpotifyCredentialsRepository(session)
            source = IngestionSourceRepository(session).polling_connection(1, "spotify")
            self.assertEqual(source.account_key, "verified")
            self.assertEqual(credentials.get_for_user(1).refresh_token, "refresh")
            self.assertNotIn("refresh_token", source.checkpoint_json or {})
            self.assertIsNone(credentials.find_oauth_state(spotify_oauth_service._state_hash(state)))

    def test_archive_rejects_expansion_and_invalid_json_and_cleans_artifact(self):
        archives = (
            ("x" * 100_000, "over-compressed"),
            ("[{", "invalid JSON"),
            ('{"item":[]}', "invalid JSON"),
        )
        for body, message in archives:
            with self.subTest(message=message):
                artifact = Path(self.temp.name, "unsafe.zip")
                with ZipFile(artifact, "w", compression=ZIP_DEFLATED) as archive:
                    archive.writestr("Streaming_History_Audio_2026.json", body)
                result = entrypoints.create_spotify_import_session(
                    self.sessions, self.profile, artifact_path=str(artifact), original_filename="unsafe.zip",
                )
                with self.assertRaisesRegex(ValueError, message):
                    self.run_import(result.import_session_id)
                self.assertEqual(self.source(result.import_session_id).import_status, "failed")
                self.assertFalse(artifact.exists())
        self.assertEqual(self.events(), [])

    def test_http_upload_rejects_wrong_extension_and_size_before_dispatch(self):
        app = FastAPI()
        app.include_router(imports.router)
        app.state.session_factory = self.sessions
        app.dependency_overrides[dependencies.detached_owned_profile] = lambda: self.profile
        settings = SimpleNamespace(data_dir=self.temp.name, spotify_import_max_zip_bytes=10)
        with TestClient(app) as client, patch.object(imports, "get_settings", return_value=settings), patch.object(
            imports, "_start_import_background_worker",
        ) as dispatch:
            for filename in ("history.json", "history.zip"):
                response = client.post("/users/profile-1/imports/spotify/upload",
                                       files={"file": (filename, b"x" * 11, "application/zip")})
                self.assertEqual(response.status_code, 422, response.text)
            dispatch.assert_not_called()
        self.assertEqual(list(Path(self.temp.name).glob("import_uploads/*.zip")), [])

    def test_preview_and_upload_recheck_authority_after_provider_and_hash(self):
        def unbind():
            with self.engine.begin() as connection:
                connection.exec_driver_sql("UPDATE users SET owner_account_id = NULL WHERE id = 1")

        def unbind_during_fetch(*args, **kwargs):
            unbind()
            return LastfmFetchResult([], 0)

        def unbind_during_hash(path):
            unbind()
            return "fixture-hash"

        request = ImportPreviewRequest(source="lastfm", lastfm_username="Fixture")
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", side_effect=unbind_during_fetch):
            with self.assertRaises(ProfileAuthorityChanged):
                entrypoints.preview_import(self.profile, self.sessions, request)

        # Restore the initial authority before attempting a new independent upload.
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE users SET owner_account_id = 1 WHERE id = 1")
        app = FastAPI()
        app.include_router(imports.router)
        app.state.session_factory = self.sessions
        app.dependency_overrides[dependencies.detached_owned_profile] = lambda: self.profile
        settings = SimpleNamespace(data_dir=self.temp.name, spotify_import_max_zip_bytes=1024)
        with TestClient(app) as client, patch.object(imports, "get_settings", return_value=settings), patch.object(
            imports, "_start_import_background_worker",
        ) as dispatch, patch.object(spotify_source, "file_sha256", side_effect=unbind_during_hash):
            with self.assertRaises(ProfileAuthorityChanged):
                client.post("/users/profile-1/imports/spotify/upload", files={"file": (
                    "history.zip", self.archive([zip_play("Song")]), "application/zip",
                )})
            dispatch.assert_not_called()
        self.assertEqual(list(Path(self.temp.name).glob("import_uploads/*.zip")), [])

    def test_cancelled_upload_keeps_committed_artifact_and_dispatches_worker(self):
        app = FastAPI()
        app.include_router(imports.router)
        app.state.session_factory = self.sessions
        app.dependency_overrides[dependencies.detached_owned_profile] = lambda: self.profile
        settings = SimpleNamespace(data_dir=self.temp.name, spotify_import_max_zip_bytes=1024)
        hashing, resume_hash, dispatched = Event(), Event(), Event()
        payload = self.archive([zip_play("Song")])

        def pause_hash(path):
            hashing.set()
            if not resume_hash.wait(timeout=5):
                raise RuntimeError("Test did not release ZIP hashing")
            return "fixture-hash"

        async def run_request():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                request = asyncio.create_task(client.post("/users/profile-1/imports/spotify/upload", files={
                    "file": ("history.zip", payload, "application/zip"),
                }))
                try:
                    self.assertTrue(await asyncio.to_thread(hashing.wait, 5))
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                finally:
                    resume_hash.set()
                self.assertTrue(await asyncio.to_thread(dispatched.wait, 5))

        with patch.object(imports, "get_settings", return_value=settings), patch.object(
            spotify_source, "file_sha256", side_effect=pause_hash,
        ), patch.object(imports, "_start_import_background_worker",
                        side_effect=lambda *_: dispatched.set()) as dispatch:
            asyncio.run(run_request())
        receipt_id, _ = dispatch.call_args.args
        receipt = self.source(receipt_id)
        self.assertEqual((receipt.user_id, receipt.import_status), (1, "queued"))
        self.assertEqual(Path(receipt.receipt_json["artifact_path"]).read_bytes(), payload)

    def test_queued_import_survives_owner_change_and_new_owner_view_is_scoped(self):
        receipt = self.queue_lastfm()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO accounts (id,email,created_at) VALUES (3, 'third@example.test', ?)",
                                       (STAMP,))
            connection.exec_driver_sql("UPDATE users SET owner_account_id = 3 WHERE id = 1")
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult([scrobble("Play")], 1)):
            self.assertEqual(self.run_import(receipt).status, "completed")
        with self.sessions() as session:
            self.assertEqual(entrypoints.import_session_logs(session, 1, receipt)[0].metadata["accepted"], 1)
            with self.assertRaises(KeyError):
                entrypoints.import_session_logs(session, 2, receipt)
            self.assertNotIn(receipt, [item.id for item in entrypoints.import_history(session, 2)])

    def test_poll_rejects_replaced_profile_identity(self):
        self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"

        def replace_profile():
            with self.engine.begin() as connection:
                connection.exec_driver_sql("DELETE FROM ingestion_sources WHERE user_id = 1")
                connection.exec_driver_sql("DELETE FROM user_spotify_credentials WHERE user_id = 1")
                connection.exec_driver_sql("DELETE FROM users WHERE id = 1")
                connection.exec_driver_sql(
                    "INSERT INTO users (id,slug,display_name,is_active,spotify_sync_enabled,profile_uuid,owner_account_id) "
                    "VALUES (1,'profile-1','Replacement',1,1,?,1)", (str(UUID(int=42)),),
                )
            self.connect()
            return [poll_play("Stale")]

        client.fetch_recent_plays.side_effect = replace_profile
        with patch.object(workflow, "create_user_spotify_client", return_value=client), self.assertRaises(TrackingConflict):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        with self.sessions() as session:
            connection = IngestionSourceRepository(session).polling_connection(1, "spotify")
            self.assertIsNone(connection.checkpoint_json)
        self.assertEqual(self.events(), [])

    def test_poll_checkpoint_rolls_back_events_and_cursor_on_status_write_failure(self):
        source_id = self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.return_value = [poll_play("Play")]
        with patch.object(workflow, "create_user_spotify_client", return_value=client), patch.object(
            SpotifyCredentialsRepository, "stage_sync_success", side_effect=RuntimeError("failed"),
        ), self.assertRaises(TrackingFailed):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        self.assertIsNone(self.source(source_id).checkpoint_json)
        self.assertEqual(self.events(), [])
        with self.sessions() as session:
            stored = SpotifyCredentialsRepository(session).get_for_user(1)
            self.assertIsNone(stored.last_successful_sync_at)
            self.assertEqual(stored.last_sync_error, str(TrackingFailed()))

    def test_lastfm_rate_limit_diagnostic_omits_protected_api_key(self):
        secret = "fixture-protected-key"
        request = httpx.Request("GET", "https://example.test/lastfm", params={"api_key": secret})
        response = httpx.Response(429, request=request)
        client = Mock()
        client.get.return_value = response
        with patch.object(lastfm_client.time, "sleep"), self.assertRaises(ValueError) as caught:
            lastfm_client._fetch_lastfm_page(
                client=client, username="fixture", api_key=secret, page=1, from_timestamp=None,
            )
        diagnostic = "".join(traceback.format_exception(caught.exception))
        self.assertIn("HTTP 429", diagnostic)
        self.assertNotIn(secret, diagnostic)
        self.assertEqual(client.get.call_count, lastfm_client.LASTFM_FETCH_RETRIES)

    def test_archive_replay_keeps_first_origin_and_skips_required_hydration(self):
        raw = zip_play(None)
        hydrated = SpotifyCatalogTrack(
            track_uri=raw["spotify_track_uri"], track_id="abc123", track_name="Hydrated song",
            album_id=None, album_name=None, album_artist_name=None, album_total_tracks=None,
            album_type=None, disc_number=None, track_number=None, album_images=[], album_release_date=None,
            raw_payload={"artists": [{"name": "Hydrated artist"}]},
        )
        rows = [
            raw, zip_play("Native", spotify_track_uri="spotify:track:different"),
            zip_play("Private", incognito_mode=True),
            zip_play("Short played", ms_played=9_000, reason_end="fwdbtn"),
            zip_play("Short but finished", ms_played=9_000, reason_end="trackdone"),
            zip_play("Podcast", spotify_track_uri="spotify:episode:episode"),
            zip_play("Malformed", skipped="false"), {},
        ]
        with patch("backend.app.services.imports.spotify.resolve_tracks_by_uri",
                   return_value={raw["spotify_track_uri"]: hydrated}) as lookup:
            first, artifact = self.queue_zip(rows)
            self.assertEqual(self.events(), [])
            summary = self.run_import(first.import_session_id)
            self.assertEqual(summary.summary.new_event_rows, 3)
            self.assertFalse(artifact.exists())
            second, _ = self.queue_zip(rows)
            self.assertEqual(second.duplicate_of_import_session_id, first.import_session_id)
            self.assertEqual(self.run_import(second.import_session_id).summary.duplicate_rows, 3)
            lookup.assert_called_once_with([raw["spotify_track_uri"]])

        self.assertEqual([event.ingestion_source_id for event in self.events()], [first.import_session_id] * 3)
        self.assertEqual(self.events()[0].original_report_json["source_payload"], raw)
        self.assertEqual(self.events()[0].original_report_json["source_metadata"]["row_index"], 1)
        self.assertEqual(self.events()[0].original_report_json["source_metadata"]["required_hydration"]["provider"], "spotify")
        counts = self.source(second.import_session_id).progress_json["counts"]
        self.assertEqual(counts, {"seen": 8, "duplicate": 3, "incognito": 1, "short_skip": 1, "not_music": 1, "invalid": 2})

    def test_extended_reimport_ignores_only_adapter_fields_and_preserves_excluded_original(self):
        originals = [zip_play(f"Song {i}", spotify_track_uri=f"spotify:track:track{i}",
                              offline_timestamp=10, reason_start="trackdone", offline=False, ip_addr="old")
                     for i in range(4)]
        first, _ = self.queue_zip(originals)
        self.run_import(first.import_session_id)
        retained = self.events()
        with self.sessions() as session, listening_write(session):
            session.get(SongEvent, retained[0].id).excluded_from_completion = 1
        changes = [{"offline_timestamp": 20}, {"reason_start": "clickrow"},
                   {"offline": True}, {"ip_addr": "new"}]
        rows = [{}] + [dict(raw, **change) for raw, change in zip(originals, changes)]
        second, _ = self.queue_zip(rows, member="endsong_another.json")
        with patch.object(entrypoints, "run_due_resolution") as resolution:
            summary = self.run_import(second.import_session_id).summary
        self.assertEqual((summary.new_event_rows, summary.duplicate_rows), (0, 4))
        self.assertNotIn(retained[0].id, resolution.call_args.kwargs.get("preferred_ids", ()))
        after = self.events()
        self.assertEqual(len(after), 4)
        self.assertEqual(after[0].original_report_json["source_payload"], originals[0])
        self.assertEqual(after[0].ingestion_source_id, first.import_session_id)
        self.assertEqual(after[0].excluded_from_completion, 1)

    def test_extended_duplicate_positions_within_archive_and_across_checkpoints(self):
        for name, write_size, batch_size in (("same batch", 300, 1000),
                                             ("write boundary", 1, 1000),
                                             ("checkpoint boundary", 300, 1)):
            with self.subTest(name=name):
                original = zip_play(name, spotify_track_uri="spotify:track:" + name.replace(" ", ""),
                                    offline_timestamp=1, reason_start="trackdone", offline=False,
                                    ip_addr="old", skipped=False, reason_end="trackdone")
                duplicate = dict(original, offline_timestamp=2, reason_start="clickrow", offline=True, ip_addr="new")
                conflict = dict(original, skipped=True)
                receipt, _ = self.queue_zip([original, duplicate, conflict])
                with patch("backend.app.database.repositories.song_event_repository.WRITE_CHUNK_ROWS", write_size), \
                     patch("backend.app.services.imports.spotify.ZIP_BATCH_ROWS", batch_size):
                    summary = self.run_import(receipt.import_session_id).summary
                counts = self.source(receipt.import_session_id).progress_json["counts"]
                self.assertEqual((summary.new_event_rows, summary.duplicate_rows), (1, 1))
                self.assertEqual(counts["conflicting_key"], 1)
                event = next(event for event in self.events() if event.ingestion_source_id == receipt.import_session_id)
                self.assertEqual(event.original_report_json["source_payload"], original)
                self.assertEqual(event.original_report_json["source_metadata"]["row_index"], 1)

    def test_extended_replay_preflight_avoids_hydration_for_changed_receipt_fields(self):
        raw = zip_play(None, offline_timestamp=10)
        hydrated = SpotifyCatalogTrack(
            track_uri=raw["spotify_track_uri"], track_id="abc123", track_name="Hydrated",
            album_id=None, album_name=None, album_artist_name=None, album_total_tracks=None,
            album_type=None, disc_number=None, track_number=None, album_images=[], album_release_date=None,
            raw_payload={"artists": [{"name": "Artist"}]},
        )
        with patch("backend.app.services.imports.spotify.resolve_tracks_by_uri",
                   return_value={raw["spotify_track_uri"]: hydrated}) as lookup:
            first, _ = self.queue_zip([raw])
            self.run_import(first.import_session_id)
            second, _ = self.queue_zip([{}, dict(raw, offline_timestamp=20)], member="endsong_other.json")
            self.assertEqual(self.run_import(second.import_session_id).summary.duplicate_rows, 1)
            lookup.assert_called_once()
        self.assertEqual(self.events()[0].original_report_json["source_payload"], raw)

    def test_extended_meaningful_payload_changes_and_basic_reports_remain_strict(self):
        original = zip_play("Song", skipped=False, reason_end="trackdone", extra=True)
        basic = {"endTime": "2026-01-02 12:01", "msPlayed": 50000,
                 "artistName": "Artist", "trackName": "Basic", "offline": False}
        first, _ = self.queue_zip([original, basic])
        self.run_import(first.import_session_id)
        variants = [dict(original, skipped=True), dict(original, reason_end="fwdbtn"),
                    dict(original, extra=1), dict(basic, offline=True)]
        second, _ = self.queue_zip(variants, member="StreamingHistory1.json")
        self.run_import(second.import_session_id)
        self.assertEqual(self.source(second.import_session_id).progress_json["counts"]["conflicting_key"], 4)
        self.assertEqual(len(self.events()), 2)

    def test_malformed_catalog_batch_retains_upload_for_retry_but_null_slots_are_absent(self):
        needed = [zip_play(None, spotify_track_uri="spotify:track:one"),
                  zip_play(None, spotify_track_uri="spotify:track:two")]
        receipt, artifact = self.queue_zip(needed)
        provider = Mock()
        provider.tracks.side_effect = [
            {}, {"tracks": [None]}, {"tracks": [{"id": "one"}, {"id": "one"}]},
            {"tracks": [{"id": "unknown"}, None]}, {"tracks": [{"id": "one"}, None]},
            {"tracks": [None, None]},
        ]
        with patch.object(spotify_catalog, "_catalog_client", return_value=provider):
            for _ in range(5):
                with self.assertRaises(SpotifyCatalogUnavailable):
                    self.run_import(receipt.import_session_id)
                self.assertTrue(artifact.exists())
                stored = self.source(receipt.import_session_id)
                self.assertEqual(stored.progress_json["phase"], "awaiting_spotify_catalog")
                self.assertIsNone(stored.checkpoint_json)
            finished = self.run_import(receipt.import_session_id)
        self.assertEqual(finished.status, "completed")
        self.assertEqual(finished.summary.failed_rows, 2)
        self.assertFalse(artifact.exists())
        self.assertEqual(self.events(), [])

    def test_zip_batches_resume_after_required_hydration_outage(self):
        raw = zip_play(None, spotify_track_uri="spotify:track:unavailable")
        receipt, artifact = self.queue_zip([zip_play("Native"), raw])
        with patch("backend.app.services.imports.spotify.ZIP_BATCH_ROWS", 1), patch(
            "backend.app.services.imports.spotify.resolve_tracks_by_uri",
            side_effect=[SpotifyCatalogUnavailable("secret provider details"), {raw["spotify_track_uri"]: None}],
        ) as lookup:
            with self.assertRaises(SpotifyCatalogUnavailable):
                self.run_import(receipt.import_session_id)
            self.assertTrue(artifact.exists())
            self.assertEqual(self.source(receipt.import_session_id).checkpoint_json["position"], [0, 1])
            self.assertEqual(len(self.events()), 1)
            self.assertEqual(self.run_import(receipt.import_session_id).summary.new_event_rows, 1)
            self.assertEqual(lookup.call_count, 2)
        self.assertEqual(self.source(receipt.import_session_id).progress_json["counts"]["missing_required_names"], 1)
        self.assertFalse(artifact.exists())

    def test_zip_acquisition_bounds_sqlite_bindings_beyond_one_streaming_batch(self):
        rows = [
            zip_play(f"Track {index}", spotify_track_uri=f"spotify:track:{uuid5(UUID(int=0), str(index)).hex}")
            for index in range(1105)
        ]
        result, _ = self.queue_zip(rows)

        def cap_bindings(_connection, _cursor, statement, parameters, context, executemany):
            if not context or "song_events" not in statement:
                return
            # Executemany binds separately; INSERT ... RETURNING may flatten rows.
            first = parameters[0] if executemany and parameters and isinstance(parameters[0], (dict, tuple, list)) else parameters
            self.assertLessEqual(len(first), 999)

        event.listen(self.engine, "before_cursor_execute", cap_bindings)
        try:
            self.assertEqual(self.run_import(result.import_session_id).summary.new_event_rows, len(rows))
        finally:
            event.remove(self.engine, "before_cursor_execute", cap_bindings)
        self.assertEqual(len(self.events()), len(rows))

    def test_lastfm_large_batch_is_staged_once_with_bounded_sql(self):
        rows = [scrobble(f"Track {index}") for index in range(1105)]
        receipt = self.queue_lastfm()
        stage = SongEventRepository.stage_batch
        calls = []

        def track_stage(repository, source, reports, **options):
            calls.append(1)
            return stage(repository, source, reports, **options)

        def cap_bindings(_connection, _cursor, statement, parameters, context, executemany):
            if context and "song_events" in statement:
                first = parameters[0] if executemany and parameters and isinstance(parameters[0], (dict, tuple, list)) else parameters
                self.assertLessEqual(len(first), 999)

        event.listen(self.engine, "before_cursor_execute", cap_bindings)
        try:
            with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, len(rows))), patch.object(
                SongEventRepository, "stage_batch", track_stage,
            ):
                self.assertEqual(self.run_import(receipt).summary.new_event_rows, len(rows))
        finally:
            event.remove(self.engine, "before_cursor_execute", cap_bindings)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.events()), len(rows))

    def test_basic_zip_accepts_names_without_uri_and_reuses_first_origin(self):
        basic = {"endTime": "2026-01-02 12:00", "artistName": "Artist", "trackName": "Song", "msPlayed": 9000}
        result, _ = self.queue_zip(
            [basic, basic, {**basic, "msPlayed": "9000"}, zip_play("Episode", spotify_track_uri=None)],
            member="StreamingHistory0.json",
        )
        summary = self.run_import(result.import_session_id).summary
        self.assertEqual((summary.new_event_rows, summary.duplicate_rows, summary.failed_rows), (1, 1, 1))
        event_row, = self.events()
        self.assertEqual(event_row.precision, "minute")
        self.assertEqual(event_row.original_report_json["source_metadata"]["row_index"], 1)
        self.assertEqual(self.source(result.import_session_id).progress_json["counts"]["not_music"], 1)

    def test_archive_traversal_fails_and_cleans_up_without_storage(self):
        queued, artifact = self.queue_zip([zip_play("Unsafe")], member="../Streaming_History_Audio_2026.json")
        with self.assertRaisesRegex(ValueError, "unsafe file path"):
            self.run_import(queued.import_session_id)
        self.assertEqual(self.source(queued.import_session_id).import_status, "failed")
        self.assertFalse(artifact.exists())
        self.assertEqual(self.events(), [])

    def test_lastfm_overlap_uses_trusted_marker_and_keeps_same_second_distinct_plays(self):
        initial = [scrobble("Song 1"), scrobble("Song 2"), scrobble("Song 1"),
                   scrobble("Song 1", str(int(LASTFM_TIME) - 1)),
                   {"name": "Now playing", "@attr": {"nowplaying": "true"}}]
        first, second = self.queue_lastfm(), self.queue_lastfm()
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", side_effect=[
            LastfmFetchResult(initial, len(initial)),
            LastfmFetchResult([initial[0], scrobble("New late play")], 2),
        ]) as fetch:
            self.assertEqual(self.run_import(first).summary.new_event_rows, 3)
            self.assertEqual(self.run_import(second).summary.new_event_rows, 1)
        self.assertIsNone(fetch.call_args_list[0].args[2])
        self.assertEqual(_lastfm_from_timestamp(fetch.call_args_list[1].args[2]), int(LASTFM_TIME) - 1)
        with self.sessions() as session:
            events = self.events()
            self.assertEqual(Counter(event.ingestion_source_id for event in events), {first: 3, second: 1})
            self.assertEqual(len({event.submitted_id for event in events}), 3)
            self.assertEqual(session.scalar(select(func.count()).select_from(ListeningAlbumListen)), 0)

    def test_lastfm_before_and_after_atomic_commit_recover_from_correct_stage(self):
        rows = [scrobble("Older", "1767355100"), scrobble("Newer")]
        receipt = self.queue_lastfm()
        from backend.app.database.repositories.listening.acquisition_batch import stage_chunk

        def interrupt_second(session, source, reports, **options):
            if reports[0].event["original_report_json"]["source_payload"]["name"] == "Newer":
                raise Interrupted()
            return stage_chunk(session, source, reports, **options)

        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, 2)) as fetch:
            with patch("backend.app.database.repositories.song_event_repository.WRITE_CHUNK_ROWS", 1), patch(
                "backend.app.database.repositories.song_event_repository.stage_chunk", interrupt_second,
            ), self.assertRaises(Interrupted):
                self.run_import(receipt)
            self.assertEqual(self.events(), [])
            self.assertEqual(self.source(receipt).progress_json["phase"], "fetching")
            with patch.object(entrypoints, "pending_import_events", side_effect=Interrupted()), self.assertRaises(Interrupted):
                self.run_import(receipt)
            self.assertEqual(self.source(receipt).progress_json["phase"], "acquired")
            self.assertEqual(len(self.events()), 2)
            self.assertEqual(fetch.call_args_list[1].args[2], None)
            with patch.object(entrypoints, "pending_import_events", wraps=entrypoints.pending_import_events) as pending:
                self.assertEqual(self.run_import(receipt).status, "completed")
                self.assertEqual(pending.call_count, 1)
            self.assertEqual(fetch.call_count, 2)
        with self.sessions() as session:
            due = SongEventRepository(session).due(now_us=utc_us(), user_id=1, source_id=receipt)
            self.assertEqual([event.id for event in due], [event.id for event in self.events()])

    def test_cross_feed_playback_dedupe_keeps_excluded_first_origin(self):
        first, _ = self.queue_zip([zip_play(" Song ")])
        self.run_import(first.import_session_id)
        original = self.events()[0]
        with self.sessions() as session, listening_write(session):
            session.get(SongEvent, original.id).excluded_from_completion = 1
        receipt = self.queue_lastfm()
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult([scrobble("song")], 1)):
            self.assertEqual(self.run_import(receipt).summary.duplicate_rows, 1)
        self.assertEqual(len(self.events()), 1)
        retained = self.events()[0]
        self.assertEqual(retained.id, original.id)
        self.assertEqual(retained.ingestion_source_id, first.import_session_id)
        self.assertEqual(retained.excluded_from_completion, 1)
        self.assertEqual(retained.original_report_json, original.original_report_json)

    def test_current_poll_due_batch_prioritizes_new_work_over_older_receipt(self):
        receipt = self.queue_lastfm()
        rows = [scrobble(f"Backlog {i}") for i in range(110)]
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, len(rows))):
            self.run_import(receipt)
        source_id = self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.return_value = [poll_play("Current song")]
        original_due = SongEventRepository.due

        def capture_due(repository, **options):
            result = original_due(repository, **options)
            self.assertEqual(result[0].ingestion_source_id, source_id)
            self.assertEqual(result[1].ingestion_source_id, receipt)
            return result

        with patch.object(workflow, "create_user_spotify_client", return_value=client), patch.object(
            SongEventRepository, "due", capture_due,
        ):
            self.assertEqual(sync_owned_spotify(self.profile, open_session=self.sessions)["pending_batch_count"], 100)

    def test_reconnect_fences_captured_worker_and_reuses_only_same_account_checkpoint(self):
        first = self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.return_value = [poll_play("First")]
        with patch.object(workflow, "create_user_spotify_client", return_value=client):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        checkpoint = self.source(first).checkpoint_json

        def switch_accounts():
            different = self.connect("new-spotify-account", "new-refresh")
            self.assertNotEqual(different, first)
            self.assertIsNone(self.source(different).checkpoint_json)
            self.assertEqual(self.connect(), first)
            return [poll_play("Stale", "stale", when="2026-01-02T12:00:01Z")]

        client.fetch_recent_plays.side_effect = switch_accounts
        with patch.object(workflow, "create_user_spotify_client", return_value=client), self.assertRaises(TrackingConflict):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        self.assertEqual(self.source(first).checkpoint_json, checkpoint)
        self.assertEqual(len(self.events()), 1)

    def test_profiles_share_submitted_uuid_without_sharing_playback(self):
        rows = [zip_play("Song")]
        for profile_id in (1, 2):
            response, _ = self.queue_zip(rows, profile=self.owned(profile_id))
            self.assertEqual(self.run_import(response.import_session_id).summary.new_event_rows, 1)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(SubmittedMetadata)), 1)
        self.assertEqual([event.user_id for event in self.events()], [1, 2])

    def test_preview_validates_missing_album_without_writes_or_provider_resolution(self):
        request = ImportPreviewRequest(source="lastfm", lastfm_username="Fixture")
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult([
            scrobble("Valid"), scrobble(["bad"]), scrobble("No time", "bad"),
            scrobble("Bad MBID", mbid={"invalid": True}),
        ], 4)):
            result = entrypoints.preview_import(self.profile, self.sessions, request)
        self.assertEqual(result.summary.new_event_rows, 1)
        self.assertEqual(result.summary.failed_rows, 3)
        self.assertIsNone(result.rows[0].album)
        self.assertEqual(self.events(), [])

    def test_stale_poll_rejects_newer_checkpoint_and_disconnect_keeps_pending_work(self):
        source_id = self.connect()
        slow, fast = Mock(), Mock()
        slow.account_id.return_value = fast.account_id.return_value = "spotify-fixture"
        fast.fetch_recent_plays.return_value = [poll_play("First"), poll_play("Second", "second")]
        def newer_worker():
            self.assertEqual(poll_connections(user_slug="profile-1", open_session=self.sessions)[0].counts["accepted_plays"], 2)
            return [poll_play("Stale", "stale")]
        slow.fetch_recent_plays.side_effect = newer_worker
        with patch.object(workflow, "create_user_spotify_client", side_effect=[slow, fast]), self.assertRaises(TrackingConflict):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.source(source_id).generation, 1)
        with self.sessions() as session:
            spotify_oauth_service.disconnect_profile(session, self.profile)
        self.assertEqual(self.source(source_id).connection_state, "disconnected")
        with self.sessions() as session:
            self.assertEqual(len(SongEventRepository(session).due(now_us=utc_us(), user_id=1)), 2)

    def test_provider_failure_and_wrong_account_leave_poll_checkpoint_unchanged(self):
        source_id = self.connect()
        client = Mock()
        client.account_id.return_value = "wrong-account"
        with patch.object(workflow, "create_user_spotify_client", return_value=client), self.assertRaises(TrackingConflict):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        client.fetch_recent_plays.assert_not_called()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.side_effect = TimeoutError("secret details")
        with patch.object(workflow, "create_user_spotify_client", return_value=client), self.assertRaises(TrackingFailed):
            sync_owned_spotify(self.profile, open_session=self.sessions)
        self.assertIsNone(self.source(source_id).checkpoint_json)
        self.assertEqual(self.events(), [])

    def test_conflicting_stable_key_is_counted_without_overwriting_origin(self):
        source_id = self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        first = poll_play("Original")
        second = poll_play("Changed metadata")
        client.fetch_recent_plays.side_effect = [[first], [second]]
        with patch.object(workflow, "create_user_spotify_client", return_value=client):
            self.assertEqual(sync_owned_spotify(self.profile, open_session=self.sessions)["accepted_plays"], 1)
            self.assertEqual(sync_owned_spotify(self.profile, open_session=self.sessions)["accepted_plays"], 0)
        self.assertEqual(self.source(source_id).checkpoint_json["counts"], {"seen": 1, "conflicting_key": 1})
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0].original_report_json["source_payload"], first)

    def test_poll_replay_uses_type_aware_json_equality(self):
        source_id = self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        first = poll_play("Original")
        first["extra"] = {"nested": [True, {"flag": False}]}
        reordered = dict(reversed(list(first.items())))
        changed_true = dict(first, extra={"nested": [1, {"flag": False}]})
        changed_false = dict(first, extra={"nested": [True, {"flag": 0}]})
        client.fetch_recent_plays.side_effect = [[first], [reordered], [changed_true], [changed_false]]
        with patch.object(workflow, "create_user_spotify_client", return_value=client):
            for _ in range(4):
                sync_owned_spotify(self.profile, open_session=self.sessions)
                counts = self.source(source_id).checkpoint_json["counts"]
                if _ == 1:
                    self.assertEqual(counts["duplicate"], 1)
                elif _ > 1:
                    self.assertEqual(counts["conflicting_key"], 1)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0].original_report_json["source_payload"], first)
