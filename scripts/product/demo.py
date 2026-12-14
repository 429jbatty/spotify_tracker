"""Seed synthetic journeys in a temporary database and run the real report."""
import json
import random
import sqlite3
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from export import export

DAY = 86400


def seed(db, now):
    rng = random.Random(429)
    db.execute("CREATE TABLE product_events(event_name, occurred_at_us, visitor_id, account_id, properties_json)")

    def emit(name, at, actor=None, visitor=None, **props):
        if at < now:
            db.execute("INSERT INTO product_events VALUES(?,?,?,?,?)",
                       (name, at * 1000000, visitor, actor, json.dumps(props)))

    visitor = 0
    for day in range(100, -1, -1):
        for _ in range(rng.randint(13, 36)):
            visitor += 1
            start = now - day * DAY - rng.randrange(DAY)
            channel = rng.choice(["reddit", "reddit", "google", "newsletter", "direct", "bsky.app"])
            emit("landing_page_viewed", start, visitor=visitor, utm_source=channel)
            if rng.random() > (0.32 if channel == "newsletter" else 0.21):
                continue
            joined = start + rng.randrange(120, 1800)
            emit("account_created", joined, visitor, visitor)
            if rng.random() > 0.91:
                continue
            emit("profile_created", joined + 40, visitor)
            tracking = rng.random() < 0.39
            if tracking:
                emit("tracking_connected", joined + 900, visitor)
                if rng.random() < 0.81:
                    emit("tracking_working", joined + 5600, visitor)
            imported = rng.random() < 0.68
            if imported:
                emit("import_started", joined + 60, visitor)
                emit("import_completed", joined + 180, visitor, source_id=visitor, source=rng.choice(["spotify", "lastfm"]),
                     success=rng.random() < 0.92, accepted=rng.randrange(500, 42000))
            if rng.random() > 0.77:
                continue
            active = joined + rng.randrange(300, 3600)
            emit("album_logged", active, visitor, source_ids=[visitor] if imported else [])
            for section, rate in zip(["discovery", "library", "releases", "connections"], [0.98, .86, .51, .29]):
                if rng.random() < rate:
                    emit("page_viewed", active + rng.randrange(20, DAY), visitor, section=section)
            for offset, rate in [(7, .32), (30, .17)]:
                if rng.random() < rate + .29 * tracking:
                    emit("page_viewed", active + offset * DAY, visitor, section="library")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        source = Path(folder) / "demo.sqlite"
        with sqlite3.connect(source) as db:
            seed(db, int(time.time()))
        db.close()
        export(source, Path(sys.argv[1]), example=True)
