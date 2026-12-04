"""Frozen migration facts survive owner deletion and source receipt completion."""

from sqlalchemy import or_, select

from backend.app.database.models.listening import IngestionSource, ListeningAlbum


class LegacyOverlap(ValueError):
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
