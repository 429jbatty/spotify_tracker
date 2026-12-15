"""Build a standalone, replaceable product report without copying the live database."""
import argparse
import sqlite3
import time
from pathlib import Path
from tempfile import TemporaryDirectory


def export(source, destination, *, exclude=None, example=False, now=None):
    destination = destination.resolve()
    if destination == source.resolve():
        raise ValueError("Choose a separate report file")
    if destination.exists():
        with sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True) as existing:
            existing.execute("SELECT as_of, example FROM report")
    with TemporaryDirectory(dir=destination.parent) as directory:
        temp = Path(directory) / "product.sqlite"
        db = sqlite3.connect(temp, uri=True)
        try:
            db.execute("ATTACH DATABASE ? AS src", (source.resolve().as_uri() + "?mode=ro",))
            db.execute("CREATE TEMP TABLE settings(excluded, as_of, example)")
            db.execute("INSERT INTO settings VALUES (?,?,?)", (exclude, now or int(time.time()), example))
            db.executescript("BEGIN;\n" + Path(__file__).with_name("report.sql").read_text() + "\nCOMMIT;")
        finally:
            db.close()
        temp.chmod(0o600)
        temp.replace(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--exclude-account", type=int)
    group.add_argument("--include-all", action="store_true")
    args = parser.parse_args()
    export(args.source, args.destination, exclude=args.exclude_account)
