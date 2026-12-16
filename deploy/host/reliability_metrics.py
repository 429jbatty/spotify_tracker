#!/usr/bin/env python3
"""Collect independent Albumary health signals on the Proxmox host."""

import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
import time
from urllib.request import Request, urlopen

MOUNT = Path("/mnt/proxmox-usb-backup")
OUTPUT = Path("/var/lib/prometheus/node-exporter/albumary.prom")
SQLITE = r"albumary-sqlite\.[0-9]{8}-[0-9]{6}\.sqlite\.gz"
CONTAINER = r"vzdump-lxc-105-[0-9_]{10}-[0-9_]{8}\.tar\.zst"


def completed(item):
    if item.is_symlink() or not item.is_file() or not item.stat().st_size:
        return False
    if item.name.endswith(".tar.zst"):
        log = item.with_suffix("").with_suffix(".log")
        if log.is_symlink() or not log.is_file():
            return False
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 4096))
            return b"Finished Backup of VM 105 (" in stream.read()
    return True


def latest(directory, pattern):
    """Return zero for missing or inaccessible backup storage."""
    try:
        return int(max((item.stat().st_mtime for item in directory.iterdir()
                        if re.fullmatch(pattern, item.name) and completed(item)), default=0))
    except OSError:
        return 0


def api_up():
    try:
        request = Request("https://app.albumary.net/api/health",
                          headers={"User-Agent": "Albumary/1.0 (availability monitor)"})
        with urlopen(request, timeout=8) as response:
            return int(response.status == 200 and json.loads(response.read(1024)).get("status") == "healthy")
    except (OSError, ValueError, AttributeError):
        return 0


def disk_free():
    try:
        result = subprocess.check_output(
            ["pct", "exec", "105", "--", "df", "-B1", "--output=avail", "/opt/spotify_tracker/data"],
            timeout=10, text=True,
        )
        return int(result.splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return -1


def collect():
    mounted = MOUNT.is_mount()
    return {
        "api_up": api_up(),
        "disk_available_bytes": disk_free(),
        "sqlite_backup_timestamp_seconds": latest(MOUNT / "albumary-sqlite", SQLITE) if mounted else 0,
        "container_backup_timestamp_seconds": latest(MOUNT / "dump", CONTAINER) if mounted else 0,
        "probe_timestamp_seconds": int(time.time()),
    }


def publish(metrics, output):
    with NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        try:
            for name, value in metrics.items():
                stream.write(f"albumary_{name} {value}\n".encode())
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.replace(stream.name, output)
        finally:
            Path(stream.name).unlink(missing_ok=True)


if __name__ == "__main__":
    publish(collect(), OUTPUT)
