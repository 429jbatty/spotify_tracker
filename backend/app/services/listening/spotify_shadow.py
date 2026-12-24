"""Compare Spotify album evidence with actual published credits, without writes."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import re

from .qualification import Credit, qualify


@dataclass(frozen=True)
class EditionPlay:
    album: str
    track: str
    total: int
    credit: Credit
    kind: str = "album"


def _object(value):
    return value if isinstance(value, dict) else {}


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", value)


def edition_play(row):
    """Validate a retained direct poll. Never fill blanks from catalog matches."""
    report = _object(row["report"])
    metadata = _object(report.get("source_metadata"))
    ids = _object(_object(report.get("supplied_ids")).get("spotify"))
    track = _object(_object(report.get("source_payload")).get("track"))
    album = _object(track.get("album"))
    album_id, track_id = album.get("id"), track.get("id")
    disc, number, total = track.get("disc_number"), track.get("track_number"), album.get("total_tracks")
    if (row["excluded"] or metadata.get("format") != "recent_play"
            or track.get("type", "track") != "track" or track.get("is_local", False) is not False
            or album.get("album_type") not in ("album", "single", "compilation") or not _id(album_id) or not _id(track_id)
            or ids.get("track_id") != track_id or ids.get("album_id") != album_id
            or type(metadata.get("disc_number")) is not int or metadata["disc_number"] != disc
            or ("track_uri" in ids and ids["track_uri"] != f"spotify:track:{track_id}")
            or ("uri" in track and track["uri"] != f"spotify:track:{track_id}")
            or ("uri" in album and album["uri"] != f"spotify:album:{album_id}")
            or any(type(n) is not int or n < 1 for n in (disc, number, total))):
        return None
    return EditionPlay(album_id, track_id, total, Credit(row["event_id"], row["time_us"], (disc, number)),
                       album["album_type"])


def coherent(plays):
    """Require one denominator, a bidirectional identity map and feasible disc sizes."""
    total = plays[0].total
    tracks, slots, maxima = {}, {}, {}
    for play in plays:
        slot = play.credit.slot
        if (play.kind != "album" or play.total != total or tracks.setdefault(play.track, slot) != slot
                or slots.setdefault(slot, play.track) != play.track):
            return False
        disc, number = slot
        maxima[disc] = max(maxima.get(disc, 0), number)
    # Each missing disc up to the highest observed disc needs at least one song.
    return max(maxima) + sum(n - 1 for n in maxima.values()) <= total


def project(plays):
    """Return prefixes and report counts for one profile in replay order."""
    editions = defaultdict(list)
    for play in plays:
        editions[play.album].append(play)
    eligible = conflicting = 0
    prefixes = []
    for group in editions.values():
        if not any(p.kind == "album" for p in group):
            continue
        if not coherent(group):
            conflicting += len(group)
            continue
        eligible += len(group)
        prefixes.extend(qualify((p.credit for p in group), total=group[0].total, first=(1, 1)))
    return prefixes, eligible, conflicting


def compare(rows, *, include_holds=False):
    """Report anonymous counts. A one-to-one shared credit is overlap, never proof of identity."""
    plays, outcomes, published = [], {}, set()
    holds = []
    for row in rows:
        outcomes[row["event_id"]] = (row["listen"], row["status"], row["reason"])
        if row["listen"] is not None:
            published.add(row["listen"])
        if play := edition_play(row):
            plays.append(play)

    prefixes, eligible, conflicting = project(plays)
    links = [{outcomes[i][0] for i in p.event_ids if outcomes[i][0] is not None} for p in prefixes]
    uses = Counter(key for partners in links for key in partners)
    counts = Counter()
    for prefix, partners in zip(prefixes, links, strict=True):
        evidence = [outcomes[i] for i in prefix.event_ids]
        if include_holds and not partners:
            reasons = sorted({reason for _, _, reason in evidence if reason})
            review = any(status == "conflict" for _, status, _ in evidence)
            retry = [i for i in prefix.event_ids if outcomes[i][1] in ("pending", "no_match")]
            holds.append(dict(start_us=prefix.start_us, crossing_us=prefix.crossing_us,
                              event_ids=prefix.event_ids, reasons=reasons,
                              action="review" if review or not retry else "retry",
                              retry_ids=[] if review else retry))
        if partners:
            paired = len(partners) == 1 and uses[next(iter(partners))] == 1
            counts["paired" if paired else "ambiguous"] += 1
        elif any(status == "conflict" or reason == "bonus_track" for _, status, reason in evidence):
            counts["conflicting_or_bonus"] += 1
        elif any(status != "resolved" for _, status, _ in evidence):
            counts["unresolved"] += 1
        else:
            counts["resolved_unpaired"] += 1
    result = dict(polls=len(outcomes), eligible_reports=eligible,
                conflicting_reports=conflicting, candidates=len(prefixes),
                automatic_with_poll_credit=len(published), standard_only=len(published - uses.keys()),
                dispositions=dict(counts))
    if include_holds:
        result["holds"] = holds
    return result
