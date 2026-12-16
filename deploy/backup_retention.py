"""Rotate only complete, verified snapshots from successful deployments."""

from datetime import datetime, timezone
import json
import os
import re
from uuid import uuid4

from deploy.listening_cutover import digest, revision

FORMAT = "albumary-deployment-backup-v1"
KEEP = 2
STAMP = r"[0-9]{8}T[0-9]{12}Z"


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(snapshot, commit):
    """Publish the private staging directory atomically before checkout mutation."""
    staging = snapshot.parent
    directory = staging.parent
    metadata = {
        "format": FORMAT,
        "created_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"),
        "previous_commit": commit,
        "schema_revision": revision(snapshot),
        "sha256": digest(snapshot),
    }
    manifest = staging / "manifest.json"
    manifest.touch(mode=0o600, exist_ok=False)
    with manifest.open("w") as stream:
        json.dump(metadata, stream)
        stream.flush()
        os.fsync(stream.fileno())
    _sync(staging)
    pending = directory / "pending"
    if check_pending(directory):
        # A previous run did not reach post-health rotation. Preserve its
        # evidence outside the pool of automatic deletion candidates.
        pending.rename(directory / f"protected-{uuid4().hex}")
    staging.rename(pending)
    _sync(directory)
    return pending / snapshot.name


def _validate(bundle):
    """Reject unknown layouts, symlinks, incomplete backups and changed files."""
    if (bundle.is_symlink() or not bundle.is_dir()
            or {item.name for item in bundle.iterdir()} != {"backup.sqlite", "manifest.json"}
            or any(item.is_symlink() or not item.is_file() for item in bundle.iterdir())):
        raise ValueError("Unexpected deployment backup layout")
    metadata = json.loads((bundle / "manifest.json").read_text())
    stamp = metadata["created_utc"]
    if (metadata["format"] != FORMAT or not re.fullmatch(STAMP, stamp)
            or not re.fullmatch("[a-f0-9]{40}", metadata["previous_commit"])
            or not metadata["schema_revision"]
            or bundle.name not in ("pending", f"verified-{stamp}")
            or digest(bundle / "backup.sqlite") != metadata["sha256"]):
        raise ValueError("Invalid deployment backup manifest or checksum")
    return stamp


def check_pending(directory):
    """Surface stale or damaged evidence while the previous release is running."""
    pending = directory / "pending"
    if not pending.exists() and not pending.is_symlink():
        return False
    _validate(pending)
    return True


def rotate(directory):
    """Promote the current snapshot after health checks, retaining two successes."""
    pending = directory / "pending"
    newest = directory / f"verified-{_validate(pending)}"
    previous = sorted(path for path in directory.iterdir() if re.fullmatch(f"verified-{STAMP}", path.name))
    if previous and newest <= previous[-1]:
        raise ValueError("Deployment backup timestamp did not advance")
    for bundle in previous:
        _validate(bundle)
    pending.rename(newest)
    _sync(directory)
    for bundle in (previous + [newest])[:-KEEP]:
        # Never recurse through a directory, even one with a recognized name.
        (bundle / "backup.sqlite").unlink()
        (bundle / "manifest.json").unlink()
        bundle.rmdir()
    _sync(directory)
    return newest / "backup.sqlite"
