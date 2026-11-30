from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.cache_files import write_json_atomically

_RECORD_VERSION = 1


def default_fetch_record_path() -> Path:
    return Path.home() / ".herdrmap" / "cache" / "fetches.json"


class FetchRecord:
    # When `worktree ls --fetch` or `worktree rm` last fetched each repository successfully
    # (epoch seconds, by common dir). herdrmap fetches with --no-write-fetch-head, so this is
    # where its own fetches are remembered. With a path it is kept in that JSON file between
    # runs (an unreadable file is ignored, a failed write only logs); without one, for this run
    # only. Thread-safe.
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._loaded = path is None
        self._times: dict[str, float] = {}
        self._changed = False

    def _load(self) -> None:
        # Called with the lock held.
        if self._loaded or self._path is None:
            return
        self._loaded = True
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return
        if not isinstance(document, dict) or document.get("version") != _RECORD_VERSION:
            return
        fetched = document.get("fetched")
        if isinstance(fetched, dict):
            self._times = {
                key: float(value)
                for key, value in fetched.items()
                if isinstance(key, str) and isinstance(value, int | float)
            }

    def recorded(self, common: Path) -> float | None:
        with self._lock:
            self._load()
            return self._times.get(str(common))

    def record(self, common: Path, fetched_at: float) -> None:
        with self._lock:
            self._load()
            self._times[str(common)] = fetched_at
            self._changed = True

    def save(self) -> None:
        # Writes the file when a fetch was recorded since the last save.
        with self._lock:
            if self._path is None or not self._changed:
                return
            times = dict(self._times)
            self._changed = False
        write_json_atomically(self._path, {"version": _RECORD_VERSION, "fetched": times})


def last_fetched(common: Path, record: FetchRecord | None) -> datetime | None:
    # The newest of the repository's non-empty FETCH_HEAD files (its own and each worktree's)
    # and herdrmap's recorded fetch; None when there is neither.
    times = [
        fetched_at
        for fetched_at in (
            git.last_fetched(common),
            record.recorded(common) if record is not None else None,
        )
        if fetched_at is not None
    ]
    return datetime.fromtimestamp(max(times), tz=UTC) if times else None


def last_fetch_is_recorded(common: Path, record: FetchRecord | None) -> bool:
    # Whether last_fetched's time is herdrmap's own recorded fetch (at least as new as every
    # non-empty FETCH_HEAD), so it is known which refs it refreshed.
    recorded = record.recorded(common) if record is not None else None
    if recorded is None:
        return False
    fetch_head = git.last_fetched(common)
    return fetch_head is None or recorded >= fetch_head
