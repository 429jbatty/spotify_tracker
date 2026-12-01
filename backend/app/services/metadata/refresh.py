"""Apply a confident provider result to the current shared album record."""

import copy
from dataclasses import dataclass

import structlog
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile, ProfileAuthorityChanged
from backend.app.clients import musicbrainz as mb
from backend.app.database.engine import SessionFactory
from backend.app.database.models import User
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_operation_targets import AlbumTarget
from backend.app.database.repositories.album_records import catalog_record
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read, begin_write
from backend.app.persistence_logging import database_error_fields
from backend.app.services.auth.entrypoints import begin_profile_write

from . import lookup
from .records import metadata_match_confidence

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class OperatorProfile:
    id: int
    uuid: str
    slug: str


@dataclass(frozen=True, slots=True)
class RefreshSelection:
    target: AlbumTarget
    artist: str
    title: str

    @classmethod
    def from_album(cls, album) -> "RefreshSelection":
        return cls(AlbumTarget.from_album(album), album.artist, album.name)


@dataclass(frozen=True, slots=True)
class RefreshedAlbum:
    record: dict
    warnings: list[str]


class NoMetadataError(LookupError):
    pass


class LowConfidenceMetadataError(LookupError):
    pass


class AlbumChanged(ValueError):
    def __init__(self) -> None:
        super().__init__("The album changed during metadata lookup. Please try again.")


def require_operator_profile(session: Session, profile: OperatorProfile) -> User:
    user = UserRepository(session).find_by_slug(profile.slug)
    if user is None or (user.id, user.profile_uuid) != (profile.id, profile.uuid):
        raise ProfileAuthorityChanged()
    return user


def merge_refreshed_metadata(record: dict, refreshed: dict) -> tuple[dict, list[str]]:
    ignored = {"id", "album_key", "_manual_input_identity", "_refresh_warnings"}
    merged = {key: copy.deepcopy(value) for key, value in record.items() if key not in ignored}
    warnings = []

    for key, value in refreshed.items():
        if key in ignored or key in {"listen_history", "local_image_path"}:
            continue
        if value is None and merged.get(key) is not None:
            warnings.append(f"Preserved existing {key}; refreshed value was null.")
            continue
        merged[key] = copy.deepcopy(value)
        if key == "image_url" and value is not None and "remote_image_url" not in refreshed:
            merged["remote_image_url"] = copy.deepcopy(value)
    return merged, warnings


def _fetch_metadata(selection: RefreshSelection, spotify_url: str | None) -> dict:
    artist, title = selection.artist, selection.title
    if not artist or not title:
        raise ValueError("Album record must include artist and name.")

    refreshed = lookup.get_album_metadata(artist, title, spotify_url=spotify_url)
    if not refreshed:
        raise NoMetadataError(f"No metadata returned for {artist} - {title}.")

    confidence = metadata_match_confidence(refreshed)
    if confidence < lookup.CANONICAL_AUTO_APPLY_CONFIDENCE:
        raise LowConfidenceMetadataError(
            f"Metadata confidence {confidence} is below automatic refresh threshold "
            f"for {artist} - {title}."
        )
    return refreshed


def _validate_target(target: AlbumTarget, album) -> None:
    if AlbumTarget.from_album(album) != target:
        raise AlbumChanged()


def refresh_selection(
    sessions: SessionFactory,
    profile: AuthorizedProfile | OperatorProfile,
    selection: RefreshSelection,
    *,
    spotify_url: str | None = None,
) -> RefreshedAlbum:
    target = selection.target
    try:
        if isinstance(profile, OperatorProfile):
            with sessions() as session:
                begin_read(session)
                library = AlbumLibrary(session, require_operator_profile(session, profile))
                current = library.require_member(target.album_id)
                _validate_target(target, current)
                selection = RefreshSelection.from_album(current)

        provider_record = _fetch_metadata(selection, spotify_url)
        with sessions() as session:
            if isinstance(profile, AuthorizedProfile):
                user = begin_profile_write(session, profile)
            else:
                begin_write(session)
                user = require_operator_profile(session, profile)
            library = AlbumLibrary(session, user)
            try:
                current = library.require_member(target.album_id)
            except KeyError as exc:
                raise AlbumChanged() from exc
            _validate_target(target, current)
            refreshed, warnings = merge_refreshed_metadata(catalog_record(current), provider_record)
            result = library.replace_metadata(target.album_id, refreshed)
    except Exception as exc:
        log_refresh_failure(target.album_key, exc, album_id=target.album_id)
        raise

    logger.info("album_metadata_refreshed", album_id=target.album_id, warning_count=len(warnings))
    return RefreshedAlbum(result, warnings)


def refresh_failure(exc: Exception) -> tuple[str, str]:
    """Return safe status and detail for maintenance reports."""
    if isinstance(exc, NoMetadataError):
        return "skipped_no_match", str(exc)
    if isinstance(exc, LowConfidenceMetadataError):
        return "skipped_low_confidence", str(exc)
    if isinstance(exc, (AlbumChanged, ProfileAuthorityChanged)):
        return "failed", str(exc)
    if isinstance(exc, LookupError):
        return "skipped_no_match", "No matching album in this profile."
    if isinstance(exc, ValueError) and str(exc).startswith("Album key already exists: "):
        return "skipped_duplicate_key", "An album already uses the refreshed key."
    if isinstance(exc, mb.NetworkError):
        return "failed_network", "MusicBrainz could not be reached."
    return "failed", f"Metadata refresh failed ({type(exc).__name__})."


def log_refresh_failure(key: str, exc: Exception, *, album_id: int | None = None) -> None:
    reason, _ = refresh_failure(exc)
    logger.warning(
        "album_metadata_refresh_failed", album_id=album_id, album_key=key, reason=reason,
        error_type=type(exc).__name__, **database_error_fields(exc),
    )
