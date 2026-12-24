"""Cross-check the shadow projector against frozen qualification and PR #88."""

from collections import Counter, defaultdict
import json

from backend.app.services.listening.qualification import Credit
from backend.app.services.listening.spotify_shadow import EditionPlay, project
from . import november
from .native_trial import native
from .production import PRIVATE, evaluate
from .upgrade_replay import load_capture


def projection(events):
    """The anonymized fixture has numeric aliases and lacks raw envelope fields."""
    profiles = defaultdict(list)
    for index, e in enumerate(events):
        if e["excluded"]:
            continue
        profiles[e["profile"]].append(EditionPlay(
            str(e["album"]), str(e["track"]), e["total"],
            Credit(index, e["offset"], (e["disc"], e["number"])), e["kind"],
        ))
    links = {}
    for profile, plays in profiles.items():
        prefixes, _, _ = project(plays)
        for prefix in prefixes:
            album = events[prefix.event_ids[0]]["album"]
            for index in prefix.event_ids:
                links[index] = profile, album, album, prefix.crossing_us
    return links


def benchmark(data):
    events = data["feeds"]["spotify"]
    links = projection(events)
    if links != native(events):
        raise ValueError("Shadow credit membership or timing differs from the offline experiment")
    standard = {}
    evaluate(data, "spotify", crossing_indices=standard)
    paired = november.compare([dict(e, published=links.get(i)) for i, e in enumerate(events)])
    overlap = {key: set() for key in standard.values()}
    for i, session in standard.items():
        if i in links:
            overlap[session].add(links[i])
    uses = Counter(key for matches in overlap.values() for key in matches)
    unique = sum(len(matches) == 1 and uses[next(iter(matches))] == 1 for matches in overlap.values())
    return dict(plays=len(events), shadow=len(set(links.values())), contributors=len(links),
                november=len(paired["candidates"]), paired_november=paired["paired"],
                projected_standard=len(overlap), paired_standard=unique)


if __name__ == "__main__":
    print(json.dumps(benchmark(load_capture(PRIVATE)), sort_keys=True))
