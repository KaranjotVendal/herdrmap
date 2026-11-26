from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

SIZE_CACHE_TTL_SECONDS = 3600.0
_DU_TIMEOUT_SECONDS = 120.0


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
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        except OSError as e:
            logger.warning(f"size cache {self._path} could not be written: {e}")
