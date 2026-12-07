"""Owner library operations through one authorized, caller-owned listening write."""

from contextlib import contextmanager

from backend.app.album_identity import normalized_artist_title_identity
from backend.app.database.repositories.album_operation_targets import AlbumTarget
from backend.app.database.repositories.album_records import album_display_key, listen_time
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.auth.entrypoints import read_profile_snapshot, require_current_profile
from backend.app.services.listening.plays import utc_us
from backend.app.services.listening.resolution_inputs import CatalogFacts
from backend.app.services.metadata.records import listening_album_description, listening_cover_url
from backend.app.user_tags import normalize_user_tags

from .activity import emit_activity
from .manual import prepare_manual_metadata


@contextmanager
def _owned_write(session, profile):
    # The authorization dependency may have opened a read snapshot. Acquire the
    # write lock before rechecking authority, membership or a selected album.
    session.rollback()
    with listening_write(session):
        user = require_current_profile(session, profile)
        yield ListeningLibraryRepository(session, user.id), (user.id, user.slug)


def create_manual_album(profile, sessions, fields, *, listen_date=None):
    """Save one explicitly entered album, with an optional independent manual listen.

    Args:
        profile: Owner identity rechecked after off-lock metadata preparation.
        sessions: Session factory for provider preparation and committed library changes.
        fields: Validated user-entered album metadata and optional provider links.
        listen_date: Optional owner-entered date or offset-qualified timestamp.
    """
    artist, title = fields["artist"].strip(), fields["name"].strip()
    if not artist or not title:
        raise ValueError("Enter both an artist and album title.")
    listened_at = listen_time(listen_date)[0] if listen_date else None
    now_us = utc_us()
    with sessions() as session:
        profile_row = read_profile_snapshot(session, profile)
        library = ListeningLibraryRepository(session, profile_row.id)
        prior = {
            album.id: (AlbumTarget.from_album(album), membership.id, membership.added_at_us)
            for album, membership in library.members_with_albums()
        }
    prepared = prepare_manual_metadata(sessions, {**fields, "artist": artist, "name": title}, now_us)
    with sessions() as session, _owned_write(session, profile) as (library, identity):
        catalog = ListeningCatalogRepository(session)
        album = _manual_album(catalog, library.user_id, fields, artist, title, prepared, now_us)
        expected = normalized_artist_title_identity(artist, title)
        for prior_id, (target, membership_id, added_at) in prior.items():
            if prior_id != album.id and target.artist_title != expected:
                continue
            try:
                current, member = library.require_member(prior_id)
            except KeyError:
                raise ValueError("The album changed during metadata lookup. Try again.") from None
            if (AlbumTarget.from_album(current), member.id, member.added_at_us) != (target, membership_id, added_at):
                raise ValueError("The album changed during metadata lookup. Try again.")
        added = library.membership(album.id) is None
        library.ensure(album.id, now_us=now_us, origin={"kind": "manual"})
        events = [("album_manually_added", {})] if added else []
        if listened_at is not None and not any(
            listen.source == "manual" and listen.listened_at_us == listened_at
            for listen in library.listens_for(album.id)
        ):
            library.manual_listen(album.id, listened_at_us=listened_at, now_us=now_us)
            events.append(("album_listen_added", {"listened_at": listen_date}))
        record = library.record(album.id)
    emit_activity(identity, record, events)
    return record


def _manual_album(catalog, user_id, fields, artist, title, prepared, now_us):
    """Select or create the catalog row within the guarded manual write.

    Args:
        catalog: Repository in the current listening write transaction.
        user_id: Profile that owns unresolved manual albums.
        fields: Submitted display fields and optional identity claims.
        artist: Trimmed submitted artist name.
        title: Trimmed submitted album title.
        prepared: Verified metadata and lookup dependencies, or None on a miss.
        now_us: Timestamp for catalog changes in UTC epoch microseconds.
    """
    private = catalog.private_album(user_id, artist, title)
    explicit = any(fields.get(field) for field in ("release_group_mbid", "release_mbid", "spotify_url", "musicbrainz_url"))
    if private is not None and not explicit:
        return private
    if prepared:
        group, reference, release, dependencies = prepared
        if any(CatalogFacts.read(catalog.session, key) != value for key, value in dependencies):
            # A concurrent writer may already have created the verified identity.
            existing = catalog.shared_group(group["id"])
            if existing is not None:
                return existing
            raise ValueError("Album metadata changed during lookup. Try again.")
        album = catalog.shared_group(group["id"])
        if album is None:
            description = listening_album_description(group, release)
            album = catalog.create(artist=description["artist"], name=description["name"],
                                   album_key=album_display_key(description["artist"], description["name"]),
                                   release_group_mbid=group["id"])
            catalog.update_description(album, description=description, image_url=listening_cover_url(release),
                                       now_us=now_us)
        if reference and not album.tracklist_json:
            catalog.set_reference(album.id, user_id=user_id, release_mbid=reference.release_mbid,
                                  tracklist=reference.tracklist, now_us=now_us)
        return album
    return private or catalog.create_private(
        user_id, artist, title, fields, now_us=now_us,
    )


def add_listen(session, profile, album_id, listened_at):
    at_us, _, _ = listen_time(listened_at)
    with _owned_write(session, profile) as (library, identity):
        added = library.membership(album_id) is None
        library.manual_listen(album_id, listened_at_us=at_us, now_us=utc_us())
        record = library.record(album_id)
    events = [("album_manually_added", {})] if added else []
    events.append(("album_listen_added", {"listened_at": listened_at}))
    emit_activity(identity, record, events)
    return record


def edit_listen(session, profile, album_id, listen_id, listened_at):
    at_us, display, precision = listen_time(listened_at)
    with _owned_write(session, profile) as (library, _):
        library.edit_listen(album_id, listen_id, listened_at_us=at_us, display=display, precision=precision)
        return library.record(album_id)


def remove_listen(session, profile, album_id, listen_id):
    with _owned_write(session, profile) as (library, identity):
        library.require_listen(album_id, listen_id)
        library.remove_listen(listen_id, now_us=utc_us())
        record = library.record(album_id)
    emit_activity(identity, record, [("album_listen_removed", {"listen_id": listen_id})])
    return record


def remove_album(session, profile, album_id):
    with _owned_write(session, profile) as (library, identity):
        album, _ = library.require_member(album_id)
        record = {"id": album.id, "artist": album.artist, "name": album.name}
        library.remove_membership(album_id, now_us=utc_us())
    emit_activity(identity, record, [("album_removed", {})])


def update_feedback(session, profile, album_id, *, rating, notes):
    with _owned_write(session, profile) as (library, identity):
        _, membership = library.require_member(album_id)
        notes = (notes or "").strip() or None
        events = []
        if rating != membership.rating:
            events.append(("album_rating_removed", {}) if rating is None else (
                "album_rating_changed", {"rating": rating, "change": "added" if membership.rating is None else "updated"},
            ))
        if notes != membership.notes:
            events.append(("album_note_removed", {}) if notes is None else (
                "album_note_changed", {"change": "added" if membership.notes is None else "updated"},
            ))
        membership.rating, membership.notes = rating, notes
        record = library.record(album_id)
    emit_activity(identity, record, events)
    return record


def update_tags(session, profile, album_id, your_tags):
    with _owned_write(session, profile) as (library, identity):
        _, membership = library.require_member(album_id)
        before = set(membership.your_tags)
        membership.your_tags = normalize_user_tags(your_tags)
        after = set(membership.your_tags)
        record = library.record(album_id)
    if before != after:
        emit_activity(identity, record, [("album_tags_changed", {
            "added_tags": sorted(after - before), "removed_tags": sorted(before - after),
        })])
    return record


def update_metadata(session, profile, album_id, fields):
    with _owned_write(session, profile) as (library, _):
        album, _ = library.require_member(album_id)
        ListeningCatalogRepository(session).edit_description(album, fields, now_us=utc_us())
        return library.record(album_id)


def merge_albums(session, profile, album_id, target_id):
    with _owned_write(session, profile) as (library, _):
        library.require_member(album_id)
        return library.merge(album_id, target_id)
