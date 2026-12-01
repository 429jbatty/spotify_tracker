"""Cache a cover and responsive variants on disk."""

import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import structlog
from PIL import Image, ImageOps

logger = structlog.get_logger(__name__)

ARTWORK_VARIANT_WIDTHS = (240, 640)
ARTWORK_WEBP_QUALITY = 82
MAX_ARTWORK_BYTES = 20 * 1024 * 1024
MAX_ARTWORK_PIXELS = 25_000_000
_FORMAT_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
_LEGACY_EXTENSIONS = {*_FORMAT_EXTENSIONS.values(), ".jpeg"}
_HASHED_STEM = re.compile(r"-sha256-[0-9a-f]{12}$")
_IMAGE_ERRORS = (OSError, SyntaxError, ValueError, Image.DecompressionBombError)


@dataclass
class ArtworkCacheResult:
    album_id: int
    album_key: str
    cached: bool = False
    local_image_path: str | None = None
    error: str | None = None
    optimized: bool = False


def _http_url(url: str | None) -> bool:
    try:
        parsed = urlsplit(url or "")
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _read_image_bytes(stream) -> bytes:
    image_bytes = stream.read(MAX_ARTWORK_BYTES + 1)
    if len(image_bytes) > MAX_ARTWORK_BYTES:
        raise ValueError("Artwork exceeds the size limit.")
    return image_bytes


def download_url(url: str, timeout: int = 30) -> tuple[bytes, str | None]:
    if not _http_url(url):
        raise ValueError("Artwork URL must use HTTP or HTTPS.")
    request = Request(url, headers={"User-Agent": "spotify-tracker/1.0"})
    with urlopen(request, timeout=timeout) as response:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > MAX_ARTWORK_BYTES:
            raise ValueError("Artwork download exceeds the size limit.")
        return _read_image_bytes(response), response.headers.get("Content-Type")


class ArtworkCacheService:
    def __init__(self, media_dir: str, downloader=download_url):
        self.media_dir = Path(media_dir).resolve()
        self.artwork_dir = self.media_dir / "artwork"
        self.downloader = downloader

    def has_local_file(self, local_path: str | None) -> bool:
        return self._local_file(local_path) is not None

    def cache_album_artwork(
        self, album: dict, *, allow_download: bool = True,
    ) -> ArtworkCacheResult:
        result = ArtworkCacheResult(album_id=album["id"], album_key=album["album_key"])
        remote_url = album.get("remote_image_url") or album.get("image_url")
        identifier = _safe_filename(
            album.get("release_mbid") or album.get("release_group_mbid") or f"album-{album['id']}"
        )
        recorded = self._local_file(album.get("local_image_path"))
        if recorded and self._complete(recorded):
            logger.debug("artwork_cache_hit", album_id=result.album_id)
            return self._cached(result, recorded)

        source = recorded
        if source is None and allow_download and _http_url(remote_url):
            suffix = Path(urlsplit(remote_url).path).suffix.lower()
            if suffix not in _LEGACY_EXTENSIONS:
                suffix = ".jpg"
            source = self._local_file(f"artwork/{identifier}{suffix}")

        if source is not None:
            try:
                # A bounded read still matters if the file grows after opening it.
                fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    file_info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(file_info.st_mode):
                        raise ValueError("Artwork source is not a regular file.")
                    if file_info.st_size > MAX_ARTWORK_BYTES:
                        raise ValueError("Artwork exceeds the size limit.")
                    image_bytes = _read_image_bytes(stream)
                image, extension = _decode_image(image_bytes)
            except _IMAGE_ERRORS as exc:
                logger.warning("artwork_cache_failed", album_id=result.album_id, stage="optimize", error_type=type(exc).__name__)
                result.error = "Local artwork could not be read as a valid image."
            else:
                return self._publish(result, identifier, image_bytes, image, extension, recorded=recorded)

        if not allow_download:
            result.error = result.error or "No usable local artwork file."
            return result
        if not _http_url(remote_url):
            logger.debug("artwork_unavailable", album_id=result.album_id, reason="no_remote_url")
            result.error = result.error or "No HTTP(S) remote artwork URL."
            return result

        try:
            image_bytes, _ = self.downloader(remote_url)
        except (HTTPException, OSError, ValueError) as exc:
            logger.warning("artwork_cache_failed", album_id=result.album_id, stage="download", error_type=type(exc).__name__)
            result.error = "Artwork download failed."
            return result

        if not image_bytes:
            logger.warning("artwork_cache_failed", album_id=result.album_id, stage="download", reason="empty_response")
            result.error = "Downloaded artwork was empty."
            return result

        try:
            image, extension = _decode_image(image_bytes)
        except _IMAGE_ERRORS as exc:
            logger.warning("artwork_cache_failed", album_id=result.album_id, stage="decode", error_type=type(exc).__name__)
            result.error = "Downloaded artwork was not a valid image."
            return result
        return self._publish(result, identifier, image_bytes, image, extension)

    def _regular_artwork_file(self, path: Path) -> bool:
        try:
            return (
                not self.artwork_dir.is_symlink()
                and not path.is_symlink()
                and path.resolve().is_relative_to(self.artwork_dir)
                and path.is_file()
            )
        except (OSError, ValueError, RuntimeError):
            return False

    def _local_file(self, local_path: str | None) -> Path | None:
        if not local_path:
            return None
        relative = Path(local_path)
        if relative.parts[:1] != ("artwork",) or ".." in relative.parts:
            return None
        path = self.media_dir / relative
        return path if self._regular_artwork_file(path) else None

    def _complete(self, original: Path) -> bool:
        return bool(_HASHED_STEM.search(original.stem)) and all(
            self._regular_artwork_file(artwork_variant_path(original, width))
            for width in ARTWORK_VARIANT_WIDTHS
        ) and self._regular_artwork_file(original)

    def _publish(
        self, result: ArtworkCacheResult, identifier: str, image_bytes: bytes,
        image: Image.Image, extension: str, *, recorded: Path | None = None,
    ) -> ArtworkCacheResult:
        digest = sha256(image_bytes).hexdigest()[:12]
        output = self.artwork_dir / f"{identifier}-sha256-{digest}{extension}"
        try:
            if self.artwork_dir.is_symlink():
                raise OSError("Artwork directory cannot be a symbolic link.")
            self.artwork_dir.mkdir(parents=True, exist_ok=True)
            if not self._regular_artwork_file(output):
                with _atomic_file(output) as stream:
                    stream.write(image_bytes)
            self._write_variants(image, output)
            if not self._complete(output):
                raise OSError("Artwork files are incomplete.")
        except (OSError, ValueError) as exc:
            preserved = recorded is not None and self._regular_artwork_file(recorded)
            fields = {"fallback": "existing_artwork"} if preserved else {}
            logger.warning(
                "artwork_cache_failed", album_id=result.album_id,
                stage="optimize" if recorded else "store", error_type=type(exc).__name__, **fields,
            )
            result.error = "Artwork was preserved but not optimized." if preserved else "Artwork could not be stored."
            if preserved:
                result.local_image_path = recorded.relative_to(self.media_dir).as_posix()
                result.cached = True
            return result

        logger.debug("artwork_cached", album_id=result.album_id)
        return self._cached(result, output)

    def _write_variants(self, image: Image.Image, output_path: Path) -> None:
        for width in ARTWORK_VARIANT_WIDTHS:
            path = artwork_variant_path(output_path, width)
            if self._regular_artwork_file(path):
                continue
            variant = ImageOps.fit(image, (width, width), method=Image.Resampling.LANCZOS)
            with _atomic_file(path) as stream:
                variant.save(stream, format="WEBP", quality=ARTWORK_WEBP_QUALITY, method=6)

    def _cached(self, result: ArtworkCacheResult, path: Path) -> ArtworkCacheResult:
        result.cached = True
        result.optimized = True
        result.local_image_path = path.relative_to(self.media_dir).as_posix()
        return result


def _decode_image(image_bytes: bytes) -> tuple[Image.Image, str]:
    if len(image_bytes) > MAX_ARTWORK_BYTES:
        raise ValueError("Artwork exceeds the size limit.")
    with Image.open(BytesIO(image_bytes)) as source:
        extension = _FORMAT_EXTENSIONS.get(source.format)
        if extension is None:
            raise ValueError("Artwork format is not supported.")
        if source.width * source.height > MAX_ARTWORK_PIXELS:
            raise ValueError("Artwork dimensions exceed the pixel limit.")
        source.verify()
    with Image.open(BytesIO(image_bytes)) as source:
        return ImageOps.exif_transpose(source).convert("RGB"), extension


@contextmanager
def _atomic_file(path: Path):
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            yield temporary_file
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _safe_filename(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    return safe.strip(".-") or "artwork"


def artwork_variant_path(original_path: Path, width: int) -> Path:
    return original_path.with_name(f"{original_path.stem}-{width}.webp")
