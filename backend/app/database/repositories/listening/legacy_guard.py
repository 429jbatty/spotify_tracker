"""Frozen migration facts survive owner deletion and source receipt completion."""

from sqlalchemy import func, or_, select, tuple_

from backend.app.database.models.listening import IngestionSource, ListeningAlbum, ListeningAlbumListen, SongEvent
from ..recording_mapping_repository import DAY_US


class HistoryOverlap(ValueError):
    """An automatic prefix needs review against existing owner history."""


class ManualOverlap(HistoryOverlap):
    def __init__(self, listen_id, listened_at_us):
        super().__init__("Possible duplicate of a manual listen")
        self.listen_id = listen_id
        self.listened_at_us = listened_at_us


def check_manual_guard(session, user_id, album_id, start_us, end_us):
    """Midnight UTC is also how date-only manual entries are stored.

    Reserve each manual entry for one prefix, so a later restart still counts.
    """
    listen = ListeningAlbumListen
    claimed = func.json_extract(SongEvent.resolution_json, "$.manual_overlap.listen_id")
    claimed_at = func.json_extract(SongEvent.resolution_json, "$.manual_overlap.listened_at_us")
    used = select(claimed, claimed_at).where(SongEvent.user_id == user_id, SongEvent.album_id == album_id,
                                             SongEvent.resolution_status == "conflict", claimed.is_not(None),
                                             claimed_at.is_not(None))
    match = session.execute(select(listen.id, listen.listened_at_us).where(
        listen.user_id == user_id, listen.album_id == album_id, listen.source == "manual",
        or_(listen.listened_at_us.between(start_us, end_us),
            listen.listened_at_us == start_us - start_us % DAY_US),
        tuple_(listen.id, listen.listened_at_us).not_in(used),
    ).order_by(listen.listened_at_us.desc(), listen.id).limit(1)).one_or_none()
    if match is not None:
        raise ManualOverlap(*match)


class LegacyOverlap(HistoryOverlap):
    """A proposed performance may already be represented by migrated history."""

    pass


def check_legacy_guard(session, user_id, album, start_us, end_us, *, provider_album_ids=(), reported_names=()):
    """Reject publication that may duplicate a frozen legacy performance.

    Known album/group identities take precedence over name hints. Original names
    are conservative fallback evidence only and never replace canonical display data.
    This check does not alter events or persist a conflict; the caller handles that state.

    Args:
        session: SQLAlchemy session used to load profile-scoped migration receipts.
        user_id: Profile whose historical anchors apply.
        album: Verified candidate ListeningAlbum with canonical identity/display fields.
        start_us: First credited play time in UTC epoch microseconds.
        end_us: Qualification crossing time in UTC epoch microseconds.
        provider_album_ids: Provider album hints from the credited events' resolution evidence.
        reported_names: Original submitted (artist, release name) pairs from credited events.

    Raises:
        LegacyOverlap: A plausible same-album anchor intersects the inclusive interval.
    """
    receipts = session.scalars(select(IngestionSource).where(IngestionSource.user_id == user_id,
                                                           IngestionSource.provider == "albumary_legacy"))
    names = {(album.artist.strip().lower(), album.name.strip().lower())}
    names.update((artist.strip().lower(), release.strip().lower())
                 for artist, release in reported_names if artist and release)
    # Some old candidate anchors have only a stable album ID. Shared identities
    # cannot be reassigned, so recover their known group without trusting names.
    groups = dict(session.execute(select(ListeningAlbum.id, ListeningAlbum.release_group_mbid).where(
        or_(ListeningAlbum.owner_user_id.is_(None), ListeningAlbum.owner_user_id == user_id))).all())
    for source in receipts:
        for anchor in source.receipt_json.get("legacy_guard", {}).get("anchors", []):
            hinted = ((anchor.get("reported_artist") or "").strip().lower(),
                      (anchor.get("reported_album") or "").strip().lower())
            group = anchor.get("release_group_mbid") or groups.get(anchor.get("album_id"))
            if anchor.get("album_id") == album.id:
                same = True
            elif group is not None:
                # Canonical disagreement wins over coincidentally identical names.
                same = group == album.release_group_mbid
            else:
                same = ((all(hinted) and hinted in names) or
                        (anchor.get("provider_album_id") is not None and anchor["provider_album_id"] in provider_album_ids))
            if same and start_us <= anchor["upper_us"] and end_us >= anchor["lower_us"]:
                raise LegacyOverlap("Historical performance may already be represented; retain as a conflict")
