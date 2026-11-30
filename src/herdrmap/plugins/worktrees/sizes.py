from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from herdrmap.plugins.worktrees.cache_files import write_json_atomically
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

SIZE_CACHE_TTL_SECONDS = 3600.0
_DU_TIMEOUT_SECONDS = 120.0
# How long `worktree rm` measures its precious ignored files, all of them together; one not
# measured by then is shown as unknown.
PRECIOUS_SIZE_SECONDS = 5.0
_BLOCK_BYTES = 512
_KIB = 1024


def default_size_cache_path() -> Path:
    return Path.home() / ".herdrmap" / "cache" / "sizes.json"


def measure_kib(path: Path) -> int | None:
    # `du -sk`: the folder's disk use in KiB; None when it cannot be measured.
    try:
        completed = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=_DU_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired, OSError:
        return None
    first_field = completed.stdout.split("\t", 1)[0].strip()
    return int(first_field) if first_field.isdigit() else None


def _allocated_bytes(entry_stat: os.stat_result, seen: set[tuple[int, int]]) -> int:
    # The disk space an entry takes, as du counts it: its allocated blocks (its size where the
    # system has no block count), and a file with several hard links only the first time.
    if entry_stat.st_nlink > 1 and not stat.S_ISDIR(entry_stat.st_mode):
        identity = (entry_stat.st_dev, entry_stat.st_ino)
        if identity in seen:
            return 0
        seen.add(identity)
    blocks = getattr(entry_stat, "st_blocks", None)
    return blocks * _BLOCK_BYTES if blocks is not None else entry_stat.st_size


def disk_usage_kib(
    path: Path, deadline: float, clock: Callable[[], float] = time.monotonic
) -> int | None:
    # Like `du -sk`, in Python: the disk use of `path` and everything under it in KiB, never
    # following a symlink. None when any part cannot be read or the walk is still going at
    # `deadline` (a `clock` time).
    seen: set[tuple[int, int]] = set()
    try:
        root_stat = path.lstat()
    except OSError:
        return None
    total = _allocated_bytes(root_stat, seen)
    pending = [path] if stat.S_ISDIR(root_stat.st_mode) else []
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if clock() > deadline:
                        return None
                    total += _allocated_bytes(entry.stat(follow_symlinks=False), seen)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
    except OSError:
        return None
    return -(-total // _KIB)


def measure_within(
    paths: list[Path],
    *,
    time_limit: float = PRECIOUS_SIZE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[Path, int | None]:
    # Each path's disk_usage_kib, all within `time_limit` seconds together.
    deadline = clock() + time_limit
    return {path: disk_usage_kib(path, deadline, clock) for path in paths}


def _fresh_kib(entry: object, now: float, ttl: float) -> int | None:
    # A cached size still within its time to live; anything else (missing, stale, or written
    # in another shape) is a miss.
    if not isinstance(entry, dict):
        return None
    kib = entry.get("kib")
    measured_at = entry.get("measured_at")
    if isinstance(kib, bool) or not isinstance(kib, int):
        return None
    if isinstance(measured_at, bool) or not isinstance(measured_at, int | float):
        return None
    return kib if now - measured_at < ttl else None


class SizeCache:
    # Folder sizes by path, kept in a JSON file for `ttl` seconds so --size is cheap to repeat.
    # An unreadable cache file is ignored; a cache that cannot be written only logs.
    def __init__(
        self,
        path: Path,
        *,
        ttl: float = SIZE_CACHE_TTL_SECONDS,
        measure: Callable[[Path], int | None] = measure_kib,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._ttl = ttl
        self._measure = measure
        self._clock = clock

    def _entries(self) -> dict[str, object]:
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return {}
        return document if isinstance(document, dict) else {}

    def sizes(self, folders: list[Path]) -> dict[Path, int | None]:
        entries = self._entries()
        now = self._clock()
        sizes: dict[Path, int | None] = {}
        changed = False
        for folder in folders:
            cached_kib = _fresh_kib(entries.get(str(folder)), now, self._ttl)
            if cached_kib is not None:
                sizes[folder] = cached_kib
                continue
            measured = self._measure(folder)
            sizes[folder] = measured
            if measured is not None:
                entries[str(folder)] = {"kib": measured, "measured_at": now}
                changed = True
        if changed:
            self._save(entries)
        return sizes

    def _save(self, entries: dict[str, object]) -> None:
        write_json_atomically(self._path, entries)
