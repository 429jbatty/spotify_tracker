import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema, fixture_mbid
from backend.app.credit_projection import LEGACY_CREDIT_INGESTION_VERSION
from backend.app.database.models import AlbumCreditFact
from backend.app.database.models.listening import ListeningAlbum as Album
from backend.app.services import credit_fact_service


class CreditFactServiceTests(unittest.TestCase):
    def _session_factory(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        return sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def _seed_albums(self, session):
        legacy = Album(
            album_key="Artist - Legacy",
            release_group_mbid=fixture_mbid("legacy"),
            artist="Artist",
            name="Legacy",
            artist_mbid="artist-mbid",
            source="musicbrainz",
            entry_source="spotify_sync",
            metadata_json={
                "tracklist": [
                    {
                        "position": "1",
                        "title": "One",
                        "recording_mbid": "recording-1",
                        "credits": [
                            ["Producer One", "producer", ""],
                            ["Artist", "instrument", ""],
                        ],
                    },
                    {
                        "position": "2",
                        "title": "Two",
                        "recording_mbid": "recording-2",
                        "credits": [["Producer One", "producer", ""]],
                    },
                ]
            },
        )
        enriched = Album(
            album_key="Artist - Enriched",
            release_group_mbid=fixture_mbid("enriched"),
            artist="Artist",
            name="Enriched",
            artist_mbid="artist-mbid",
            source="musicbrainz",
            entry_source="spotify_sync",
            metadata_json={
                "tracklist": [
                    {
                        "position": "1",
                        "title": "One",
                        "recording_mbid": "recording-3",
                        "credits": [
                            {
                                "name": "Producer Two",
                                "artist_mbid": "producer-two-mbid",
                                "role": "producer",
                                "raw_credit_type": "producer",
                                "attributes": ["co"],
                                "source_scope": "recording",
                                "identity_resolution": "mbid",
                                "ingestion_version": "musicbrainz_credit_v2",
                            }
                        ],
                    }
                ]
            },
        )
        session.add_all([legacy, enriched])
        session.commit()
        return legacy.id, enriched.id

    def test_rebuild_credit_facts_projects_legacy_and_enriched_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                legacy_id, enriched_id = self._seed_albums(session)

                result = credit_fact_service.rebuild_credit_facts(session)
                facts = session.scalars(
                    select(AlbumCreditFact).order_by(
                        AlbumCreditFact.album_id,
                        AlbumCreditFact.person_name,
                    )
                ).all()

        self.assertEqual(result.inserted_count, 3)
        self.assertEqual({fact.album_id for fact in facts}, {legacy_id, enriched_id})

        legacy_producer = next(
            fact for fact in facts if fact.person_name == "Producer One"
        )
        self.assertEqual(legacy_producer.person_key, "name:producer one")
        self.assertEqual(legacy_producer.identity_resolution, "normalized_name")
        self.assertEqual(
            legacy_producer.ingestion_version,
            LEGACY_CREDIT_INGESTION_VERSION,
        )
        self.assertEqual(legacy_producer.track_count, 2)
        self.assertEqual(legacy_producer.album_track_count, 2)
        self.assertEqual(legacy_producer.track_share, 1)
        self.assertIn("legacy_credit", legacy_producer.quality_flags_json)

        primary_artist = next(fact for fact in facts if fact.person_name == "Artist")
        self.assertEqual(primary_artist.role_bucket, "other")
        self.assertIn("generic_instrument", primary_artist.quality_flags_json)
        self.assertIn("primary_artist_candidate", primary_artist.quality_flags_json)

        enriched = next(fact for fact in facts if fact.person_name == "Producer Two")
        self.assertEqual(enriched.person_key, "mbid:producer-two-mbid")
        self.assertEqual(enriched.person_mbid, "producer-two-mbid")
        self.assertEqual(enriched.identity_resolution, "mbid")
        self.assertEqual(enriched.source_scope, "recording")
        self.assertEqual(enriched.recording_mbid, "recording-3")
        self.assertIn("enriched_credit", enriched.quality_flags_json)

    def test_rebuild_credit_facts_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                self._seed_albums(session)

                first = credit_fact_service.rebuild_credit_facts(session)
                second = credit_fact_service.rebuild_credit_facts(session)
                facts = session.scalars(select(AlbumCreditFact)).all()

        self.assertEqual(first.inserted_count, 3)
        self.assertEqual(second.deleted_count, 3)
        self.assertEqual(second.inserted_count, 3)
        self.assertEqual(len(facts), 3)

    def test_rebuild_credit_facts_can_target_selected_albums(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                legacy_id, _ = self._seed_albums(session)

                result = credit_fact_service.rebuild_credit_facts(
                    session,
                    album_ids=[legacy_id],
                )
                facts = session.scalars(select(AlbumCreditFact)).all()

        self.assertEqual(result.album_ids, [legacy_id])
        self.assertEqual(result.inserted_count, 2)
        self.assertEqual({fact.album_id for fact in facts}, {legacy_id})

    def test_empty_rebuild_scope_does_not_write_or_commit_pending_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                legacy_id, enriched_id = self._seed_albums(session)
                initial = credit_fact_service.rebuild_credit_facts(session, album_ids=None)
                self.assertEqual(initial.album_ids, [legacy_id, enriched_id])
                album = session.get(Album, legacy_id)
                album.name = "Pending name"

                for album_ids in ([], [enriched_id + 1]):
                    with self.subTest(album_ids=album_ids):
                        result = credit_fact_service.rebuild_credit_facts(session, album_ids=album_ids)
                        self.assertEqual(
                            (result.album_ids, result.deleted_count, result.inserted_count), ([], 0, 0),
                        )
                        self.assertEqual(credit_fact_service.preview_credit_facts(session, album_ids=album_ids), [])
                        self.assertEqual(session.scalar(select(Album.name).where(Album.id == legacy_id)), "Legacy")
                        self.assertIn(album, session.dirty)
                        self.assertEqual(
                            set(session.scalars(select(AlbumCreditFact.album_id))), {legacy_id, enriched_id},
                        )

    def test_rebuild_credit_facts_clears_old_facts_for_empty_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            session_factory = self._session_factory(temp_dir)
            with session_factory() as session:
                legacy_id, enriched_id = self._seed_albums(session)
                credit_fact_service.rebuild_credit_facts(session)
                session.execute(
                    text("UPDATE albums SET metadata_json = :metadata WHERE id = :id"),
                    {"metadata": '{}', "id": legacy_id},
                )
                session.commit()

                preview = credit_fact_service.preview_credit_facts(session)
                self.assertEqual([fact.album_id for fact in preview], [enriched_id])
                persisted_album_ids = session.scalars(
                    select(AlbumCreditFact.album_id).order_by(AlbumCreditFact.album_id)
                ).all()
                self.assertEqual(persisted_album_ids, [legacy_id, legacy_id, enriched_id])
                result = credit_fact_service.rebuild_credit_facts(session, album_ids=[legacy_id])
                self.assertEqual(set(session.scalars(select(AlbumCreditFact.album_id))), {enriched_id})

        self.assertEqual(result.album_ids, [legacy_id])
        self.assertEqual(result.deleted_count, 2)
        self.assertEqual(result.inserted_count, 0)
        self.assertEqual(result.skipped_parse_error_count, 0)


if __name__ == "__main__":
    unittest.main()
