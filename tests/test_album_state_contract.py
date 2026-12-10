import unittest
from types import SimpleNamespace

from backend.app.database.repositories.album_records import listen_record

from backend.app.schemas import AlbumInProgress, AlbumState


def sample_album_state():
    return {
        "last_checked": "2026-04-18T16:14:25.872Z",
        "albums_in_progress": {
            "12": {
                "attempt_id": 19,
                "album_id": 12,
                "album_name": "Album In Progress",
                "artist": "Artist",
                "total_tracks": 10,
                "matched_tracks": 2,
                "first_played": "2026-04-18T15:00:00.000Z",
                "window_end": "2026-04-18T15:08:00.000Z",
            }
        },
        "completed_albums": {
            "14": {
                "id": 14,
                "artist": "Artist",
                "name": "Finished Album",
                "artist_mbid": "artist-mbid",
                "release_group_mbid": "release-group-mbid",
                "release_mbid": "release-mbid",
                "label": "Label",
                "release_year": 2026,
                "release_month": 4,
                "release_day": 18,
                "tracklist": [
                    {
                        "position": "1",
                        "title": "Opening Track",
                        "credits": [
                            ["Producer", "producer", ""],
                            {
                                "name": "Structured Producer",
                                "artist_mbid": "producer-mbid",
                                "role": "producer",
                                "raw_credit_type": "producer",
                                "attributes": [],
                                "source_scope": "recording",
                                "identity_resolution": "mbid",
                                "ingestion_version": "musicbrainz_credit_v2",
                            },
                        ],
                        "recording_mbid": "recording-mbid",
                    }
                ],
                "genres": ["rock"],
                "tags": ["indie"],
                "image_url": "https://example.test/cover.jpg",
                "listens": [{"id": 7, "listened_at": "2026-04-18T15:45:00.000Z",
                             "source": "legacy", "precision": "timestamp"}],
            }
        },
        "most_recently_listened": ["14"],
    }


class AlbumStateContractTests(unittest.TestCase):
    def test_album_state_requires_current_top_level_fields(self):
        AlbumState.model_validate(sample_album_state())

        self.assertEqual(
            set(AlbumState.model_fields),
            {
                "last_checked",
                "albums_in_progress",
                "completed_albums",
                "most_recently_listened",
            },
        )

    def test_in_progress_schema_declares_only_current_progress_fields(self):
        self.assertEqual(set(AlbumInProgress.model_json_schema()["properties"]), {
            "album_name", "artist", "attempt_id", "album_id", "total_tracks", "matched_tracks", "first_played", "window_end",
        })

    def test_completed_album_preserves_frontend_fields(self):
        state = AlbumState.model_validate(sample_album_state())
        album = state.completed_albums["14"]

        self.assertEqual(album.artist, "Artist")
        self.assertEqual(album.name, "Finished Album")
        self.assertEqual([(listen.id, listen.listened_at) for listen in album.listens], [(7, "2026-04-18T15:45:00.000Z")])
        self.assertEqual(album.release_year, 2026)
        self.assertEqual(album.release_month, 4)
        self.assertEqual(album.release_day, 18)
        self.assertEqual(album.tracklist[0].title, "Opening Track")
        self.assertEqual(album.tracklist[0].credits[1]["artist_mbid"], "producer-mbid")
        self.assertEqual(album.tags, ["indie"])
        self.assertEqual(album.genres, ["rock"])
        self.assertEqual(album.your_tags, [])
        self.assertIsNone(album.rating)
        self.assertIsNone(album.notes)
        self.assertEqual(album.image_url, "https://example.test/cover.jpg")
        self.assertNotIn("source", album.model_dump())
        self.assertNotIn("entry_source", album.model_dump())

    def test_legacy_origins_preserve_raw_evidence_but_only_publish_known_codes(self):
        for raw, expected in (("spotify_export_upload", "spotify_import"), ("lastfm", "lastfm_import"),
                              ("csv", "csv_upload"), ("manual", "manual"), ("musicbrainz", "unknown"),
                              ("private-unrecognized-value", "unknown"), (None, "unknown")):
            with self.subTest(raw=raw):
                context = {"original_source": raw, "original_listened_at": "2020", "precision": "year"}
                listen = SimpleNamespace(id=1, source="legacy", listened_at_us=0, legacy_context_json=context)
                record = listen_record(listen)
                self.assertEqual(record["origins"], [expected])
                self.assertEqual(record["listened_at"], "2020")
                self.assertEqual(context["original_source"], raw)


if __name__ == "__main__":
    unittest.main()
