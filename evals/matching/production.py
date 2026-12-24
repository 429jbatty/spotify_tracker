"""Unlabeled production coverage and offline position replay on frozen album evidence."""

from collections import Counter
import gzip
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from backend.app.database.listening_validation import track_positions
from backend.app.services.listening.plays import stable_key
from backend.app.services.metadata.listening_lookup import ListeningAlbumLookup, SourceRelease
from backend.app.services.metadata.reference import Reference, SongEvidence, same_credit, same_words

from . import november
from .windows import crossings


PRIVATE = Path(__file__).resolve().parents[2] / ".cache" / "production.json.gz"
PUBLIC = Path(__file__).with_name("production.json")


def _selection(event, album, reference, source):
    group = {"id": album["group"], "title": album["name"], "primary-type": "Album", "artist-credit-phrase": album["artist"]}
    fallback = bool(event["native"] and source and same_words(event["release_name"], album["name"])
                    and same_credit(event["artist"], album["artist"], album["names"]))
    reported = event["reported"]
    song = SongEvidence(event["title"], event["artist"], event["duration"],
                        tuple(reported) if reported else None, event["recording"])
    # Enter the production selector after album and recording lookup. Never do I/O.
    lookup = ListeningAlbumLookup(lambda operation, group_id: SimpleNamespace(reference=reference),
                                  budget=None, now_us=0)
    return lookup._select(group, song, source, event["album_basis"], None, lastfm_fallback=fallback)


def evaluate(data, provider, *, crossing_indices=None):
    events = data["feeds"][provider]
    counts = Counter()
    reasons = Counter(e["reason"] for e in events)
    references, sources, stored, replayed = {}, {}, [], []
    play_indices = []
    for index, event in enumerate(events):
        ref = event.get("ref")
        if not ref or event["excluded"]:
            counts["outside_album_replay"] += 1
            continue
        album = data["albums"][ref]
        if ref not in references:
            tracks = album["tracks"]
            eligible = [k for k, t in track_positions(tracks).items() if t.get("eligible", True)]
            references[ref] = (Reference(ref, tracks), stable_key(tracks).hex(), min(eligible), len(eligible))
        reference, digest, first, size = references[ref]
        if digest != event["digest"]:
            counts["reference_changed"] += 1
            continue
        key = event["profile"], album["group"], ref, event["offset"]
        before = tuple(event["position"]) if event["position"] else None
        after = before
        source_id = event["source"]
        if source_id and source_id not in sources:
            row = data["sources"].get(source_id) or data["albums"].get(source_id)
            if row:
                sources[source_id] = SourceRelease(source_id, row["group"], Reference(source_id, row["tracks"]))
        source = sources.get(source_id)
        if source_id and (not source or source.group_mbid != album["group"]):
            counts["missing_source"] += 1
        else:
            result = _selection(event, album, reference, source)
            after = result.position.position if result.position else None
            counts["replayed"] += 1
            counts["position_failures"] += event["reason"] == "position_not_established"
            counts["before"] += bool(before)
            counts["after"] += bool(after)
            counts["gained"] += bool(after and not before)
            counts["lost"] += bool(before and not after)
            counts["moved"] += bool(before and after and before != after)
        if before:
            stored.append((*key, before, first, size))
        if after:
            replayed.append((*key, after, first, size))
            play_indices.append(index)
    links = {}
    original, current = crossings(stored), crossings(replayed, contributors=links)
    if crossing_indices is not None:
        crossing_indices.update({play_indices[i]: key for i, key in links.items()})
    return {
        "plays": len(events), "profiles": len({e["profile"] for e in events}),
        "album_positions": reasons["matched_position"],
        "any_positions": sum(bool(e["position"]) for e in events),
        "reasons": dict(reasons), "published": data["published"][provider],
        "replay": {k: counts[k] for k in ("replayed", "position_failures", "before", "after", "gained", "lost", "moved",
                                          "outside_album_replay", "reference_changed", "missing_source")},
        "crossings": {"stored": len(original), "current": len(current),
                      "gained": len(current - original), "lost": len(original - current)},
    }


def benchmark(path, expected):
    raw = gzip.decompress(path.read_bytes())
    if sha256(raw).hexdigest() != expected:
        raise ValueError("Production capture differs from the pinned benchmark. Review separately.")
    data = json.loads(raw)
    indices = {}
    providers = {"spotify": evaluate(data, "spotify", crossing_indices=indices),
                 "lastfm": evaluate(data, "lastfm")}
    return {"sha256": expected, "providers": providers,
            "november": november.summarize(data["feeds"]["spotify"], indices)}


def load_production(path=PRIVATE, *, required=False):
    """Keep CI independent of private history and reject silent cohort changes."""
    public = json.loads(PUBLIC.read_text(encoding="utf-8"))
    if not required and not path.exists():
        return {**public, "mode": "snapshot only"}
    result = benchmark(path, public["sha256"])
    return {**public, **result, "mode": "offline position replay"}


def display_production(summary):
    print(f"\nProduction coverage  |  {summary['mode']}  |  observed at {summary['revision'][:7]}")
    for provider, row in summary["providers"].items():
        n, matched = row["plays"], row["album_positions"]
        print(f"  {provider}  {matched}/{n} album positions ({matched/n:.1%}), "
              f"{row['any_positions']}/{n} including non-albums ({row['any_positions']/n:.1%}), "
              f"{row['published']} automatic listens")
        if summary["mode"] == "snapshot only":
            continue
        r, c = row["replay"], row["crossings"]
        print(f"    Replayed {r['replayed']}/{n} plays, including {r['position_failures']}/"
              f"{row['reasons'].get('position_not_established', 0)} position failures")
        print(f"    Positions {r['before']} -> {r['after']} "
              f"(+{r['gained']} -{r['lost']}, {r['moved']} moved), isolated crossings "
              f"{c['stored']} -> {c['current']} (+{c['gained']} -{c['lost']})")
    print("  Unlabeled observations. Accuracy and false positives unknown.")
    if summary["mode"] != "snapshot only":
        print(f"  Production replay and comparison {summary['elapsed_ms']:.0f} ms")
    november.display(summary["november"], summary["mode"] != "snapshot only")
