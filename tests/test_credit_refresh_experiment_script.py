import json
import tempfile
import unittest
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema
from tests.credit_fixture_helpers import credit_album, credit_listen, credit_membership
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.job_database import job_session_factory
from backend.app.database.models import User
from one_time_scripts import _credit_refresh_experiment as experiment


class CreditRefreshExperimentScriptTests(unittest.TestCase):
    def _session_factory(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def _add_album(
        self,
        session,
        user,
        *,
        album_key,
        artist,
        name,
        metadata_json,
        listen_count=0,
    ):
        album = credit_album(
            album_key=album_key,
            artist=artist,
            name=name,
            metadata_json=metadata_json,
        )
        session.add(album)
        session.flush()
        session.add(credit_membership(user_id=user.id, album_id=album.id))
        session.flush()
        for index in range(listen_count):
            session.add(
                credit_listen(
                    user_id=user.id,
                    album_id=album.id,
                    listened_at=f"2026-01-{index + 1:02d}T00:00:00Z",
                    source="test",
                )
            )
        return album

    def _seed_fixture(self, session):
        user = User(slug="listener", display_name="Listener", is_active=True)
        session.add(user)
        session.flush()

        no_tracklist = self._add_album(
            session,
            user,
            album_key="artist-no-tracklist",
            artist="Artist",
            name="No Tracklist",
            metadata_json={},
            listen_count=3,
        )
        no_credits = self._add_album(
            session,
            user,
            album_key="artist-no-credits",
            artist="Artist",
            name="No Credits",
            metadata_json={"tracklist": [{"title": "Track", "credits": []}]},
            listen_count=2,
        )
        high_volume = self._add_album(
            session,
            user,
            album_key="artist-high-volume",
            artist="Artist",
            name="High Volume",
            metadata_json={
                "tracklist": [
                    {
                        "title": "Track",
                        "credits": [
                            [f"Person {index}", "producer", ""]
                            for index in range(25)
                        ],
                    }
                ]
            },
            listen_count=1,
        )
        covered = self._add_album(
            session,
            user,
            album_key="artist-covered",
            artist="Artist",
            name="Covered",
            metadata_json={
                "tracklist": [
                    {
                        "title": "Track",
                        "credits": [["Producer One", "producer", ""]],
                    }
                ]
            },
            listen_count=4,
        )
        session.commit()
        return {
            "no_tracklist": no_tracklist.id,
            "no_credits": no_credits.id,
            "high_volume": high_volume.id,
            "covered": covered.id,
        }

    def test_analyze_credit_quality_counts_legacy_and_enriched_credits(self):
        quality = experiment.analyze_credit_quality(
            {
                "tracklist": [
                    {
                        "title": "Track",
                        "credits": [
                            ["Legacy Producer", "producer", ""],
                            {
                                "name": "Enriched Producer",
                                "role": "producer",
                                "artist_mbid": "artist-1",
                                "source_scope": "recording",
                            },
                        ],
                    }
                ]
            }
        )

        self.assertEqual(quality.track_count, 1)
        self.assertEqual(quality.credit_count, 2)
        self.assertEqual(quality.legacy_credit_count, 1)
        self.assertEqual(quality.structured_credit_count, 1)
        self.assertEqual(quality.mbid_credit_count, 1)
        self.assertEqual(quality.scoped_credit_count, 1)

    def test_select_refresh_candidates_includes_representative_reasons(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                self._seed_fixture(session)

            with session_factory() as session:
                candidates = experiment.select_refresh_candidates(
                    session,
                    "listener",
                    limit=4,
                )

        reasons = {candidate.reason for candidate in candidates}
        self.assertIn("no_tracklist", reasons)
        self.assertIn("tracklist_no_credits", reasons)
        self.assertIn("high_credit_volume", reasons)
        self.assertIn("high_listen_covered", reasons)

    def test_select_refresh_candidates_by_id_preserves_requested_order(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                ids = self._seed_fixture(session)

            with session_factory() as session:
                candidates = experiment.select_refresh_candidates_by_id(
                    session,
                    "listener",
                    [ids["covered"], ids["no_credits"]],
                )

        self.assertEqual(
            [candidate.album_id for candidate in candidates],
            [ids["covered"], ids["no_credits"]],
        )

    def test_dry_run_results_do_not_mutate_data(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                self._seed_fixture(session)

            with session_factory() as session:
                candidates = experiment.select_refresh_candidates(
                    session,
                    "listener",
                    limit=2,
                )
                before = session.scalar(select(func.count(ListeningAlbum.id)))
                results = experiment.dry_run_results(candidates)
                after = session.scalar(select(func.count(ListeningAlbum.id)))

        self.assertEqual(before, after)
        self.assertEqual([result.status for result in results], ["dry_run_selected", "dry_run_selected"])

    def test_apply_refresh_experiment_uses_refresh_boundary_and_updates_quality(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                ids = self._seed_fixture(session)

            refreshed = {
                "artist": "Artist",
                "name": "Covered",
                "tracklist": [
                    {
                        "title": "Track",
                        "credits": [
                            {
                                "name": "Producer One",
                                "role": "producer",
                                "artist_mbid": "artist-1",
                                "source_scope": "recording",
                                "attributes": [],
                                "ingestion_version": "musicbrainz_credit_v2",
                            }
                        ],
                    }
                ],
                "source": "musicbrainz",
            }

            with (
                patch.object(experiment.refresh, "refresh_operator_album", return_value=experiment.refresh.RefreshedAlbum(refreshed, [])),
                patch("sys.argv", [
                    "credit_refresh_experiment", "--user-slug", "listener", "--apply", "--json",
                    "--album-id", str(ids["covered"]), "--database-url", str(session_factory.kw["bind"].url),
                ]),
                patch("sys.stdout", new_callable=StringIO) as stdout,
            ):
                self.assertEqual(experiment.main(), 0)
            result, = json.loads(stdout.getvalue())

        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["before"]["legacy_credit_count"], 1)
        self.assertEqual(result["after"]["structured_credit_count"], 1)
        self.assertEqual(result["after"]["mbid_credit_count"], 1)


    def test_apply_refuses_profile_replaced_after_candidate_selection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            sessions = self._session_factory(temp_dir)
            with sessions() as session:
                ids = self._seed_fixture(session)
                listener_id = UserRepository(session).require_user_by_slug("listener").id
                other = User(slug="other", display_name="Other", is_active=True)
                session.add(other)
                session.flush()
                session.add(credit_membership(user_id=other.id, album_id=ids["covered"]))
                session.commit()

            @contextmanager
            def replace_before_apply(database_url):
                with sessions() as session, listening_write(session):
                    UserRepository(session).delete_profile("listener", now_us=1)
                    session.add(User(id=listener_id, slug="listener", display_name="Replacement", is_active=True))
                    session.flush()
                    session.add(credit_membership(user_id=listener_id, album_id=ids["covered"]))
                with job_session_factory(database_url) as writer_sessions:
                    yield writer_sessions

            with (
                patch.object(experiment, "job_session_factory", replace_before_apply),
                patch("backend.app.services.metadata.refresh.mb.album_group") as remote,
                patch("sys.argv", [
                    "credit_refresh_experiment", "--user-slug", "listener", "--apply", "--json",
                    "--album-id", str(ids["covered"]), "--database-url", str(sessions.kw["bind"].url),
                ]),
                patch("sys.stdout", new_callable=StringIO) as stdout,
            ):
                self.assertEqual(experiment.main(), 0)
                remote.assert_not_called()
            result, = json.loads(stdout.getvalue())

        self.assertEqual(result["status"], "failed")
        self.assertIn("profile or its owner changed", result["error"])


if __name__ == "__main__":
    unittest.main()
