import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from backend.app.services.artwork.cache import ArtworkCacheService, artwork_variant_path
from tests.test_artwork_cache_service import image_bytes


class ArtworkCacheBoundaryTests(unittest.TestCase):
    def test_complete_cache_rejects_a_variant_symlink_and_repairs_it_in_place(self):
        payload = image_bytes(size=(20, 20))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloader = Mock(return_value=(payload, "image/jpeg"))
            service = ArtworkCacheService(root, downloader=downloader)
            album = {"id": 1, "album_key": "Artist - Album", "image_url": "https://example.test/cover.jpg"}
            first = service.cache_album_artwork(album)
            original = root / first.local_image_path
            variant = artwork_variant_path(original, 240)
            target = root / "other.jpg"
            target.write_bytes(b"outside")
            variant.unlink()
            variant.symlink_to(target)
            album["local_image_path"] = first.local_image_path

            result = service.cache_album_artwork(album)

            self.assertTrue(result.optimized)
            self.assertEqual(result.local_image_path, first.local_image_path)
            self.assertFalse(variant.is_symlink())
            self.assertEqual(target.read_bytes(), b"outside")
            downloader.assert_called_once()

    def test_optimize_rejects_a_path_outside_artwork_and_never_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "artwork").mkdir()
            outside = root / "outside.jpg"
            outside.write_bytes(image_bytes(size=(20, 20)))
            (root / "artwork" / "linked.jpg").symlink_to(outside)
            downloader = Mock(side_effect=AssertionError("Unexpected download"))
            service = ArtworkCacheService(root, downloader=downloader)
            album = {"id": 1, "album_key": "Artist - Album", "image_url": "https://example.test/cover.jpg"}
            for path in ("artwork/../outside.jpg", str(outside), "artwork/linked.jpg"):
                with self.subTest(path=path):
                    result = service.cache_album_artwork({**album, "local_image_path": path}, allow_download=False)
                    self.assertFalse(result.cached)
            self.assertEqual(sorted(path.name for path in (root / "artwork").iterdir()), ["linked.jpg"])
            downloader.assert_not_called()

    def test_optimize_reports_a_disappeared_file_without_download_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorded = root / "artwork" / "legacy.jpg"
            recorded.parent.mkdir()
            recorded.write_bytes(image_bytes(size=(20, 20)))
            downloader = Mock(side_effect=AssertionError("Unexpected download"))
            service = ArtworkCacheService(root, downloader=downloader)
            album = {
                "id": 1, "album_key": "Artist - Album",
                "local_image_path": "artwork/legacy.jpg", "image_url": "https://example.test/cover.jpg",
            }
            self.assertTrue(service.has_local_file(album["local_image_path"]))
            recorded.unlink()

            result = service.cache_album_artwork(album, allow_download=False)

            self.assertFalse(result.cached)
            self.assertIsNone(result.local_image_path)
            downloader.assert_not_called()

    def test_oversized_local_file_is_rejected_before_decode(self):
        with tempfile.TemporaryDirectory() as directory:
            recorded = Path(directory) / "artwork" / "legacy.jpg"
            recorded.parent.mkdir()
            recorded.write_bytes(image_bytes(size=(20, 20)))
            with (
                patch("backend.app.services.artwork.cache.MAX_ARTWORK_BYTES", 100),
                patch("backend.app.services.artwork.cache._decode_image") as decode,
            ):
                result = ArtworkCacheService(directory).cache_album_artwork({
                    "id": 1, "album_key": "Artist - Album", "local_image_path": "artwork/legacy.jpg",
                }, allow_download=False)
            self.assertFalse(result.cached)
            decode.assert_not_called()

    def test_failed_variant_publication_preserves_only_the_existing_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recorded = root / "artwork" / "legacy.jpg"
            recorded.parent.mkdir()
            recorded.write_bytes(image_bytes(size=(20, 20)))
            service = ArtworkCacheService(root)
            save = Image.Image.save

            def fail_second_variant(image, *args, **kwargs):
                if image.width == 640:
                    raise OSError("write failed")
                return save(image, *args, **kwargs)

            with patch.object(Image.Image, "save", fail_second_variant):
                result = service.cache_album_artwork({
                    "id": 1, "album_key": "Artist - Album", "local_image_path": "artwork/legacy.jpg",
                })

            self.assertTrue(result.cached)
            self.assertFalse(result.optimized)
            self.assertEqual(result.local_image_path, "artwork/legacy.jpg")
            self.assertTrue(recorded.is_file())
            self.assertEqual(len(list(recorded.parent.glob("*-240.webp"))), 1)
            self.assertEqual(list(recorded.parent.glob("*-640.webp")), [])
            self.assertEqual(list(recorded.parent.glob("*.tmp")), [])

    def test_directory_creation_failure_is_an_ordinary_cache_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "artwork").touch()
            service = ArtworkCacheService(
                directory, downloader=lambda _: (image_bytes(size=(20, 20)), "image/jpeg"),
            )
            result = service.cache_album_artwork({
                "id": 1, "album_key": "Artist - Album", "image_url": "https://example.test/cover.jpg",
            })
        self.assertFalse(result.cached)
        self.assertIsNone(result.local_image_path)
