from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.cache_files import write_json_atomically

# Version 1; the "listed" section (each remote's last ls-remote listing) was added without
# changing "fetched", so older readers simply ignore it.
_RECORD_VERSION = 1
_LISTED_KEY = "listed"


def default_fetch_record_path() -> Path:
    return Path.home() / ".herdrmap" / "cache" / "fetches.json"


@dataclass(frozen=True)
class RemoteListing:
    # One remote's branches as `git ls-remote --heads` listed them ({branch: commit}) and
    # when (epoch seconds).
    listed_at: float
    heads: dict[str, str]


class FetchRecord:
    # When `worktree ls --fetch` or `worktree rm` last fetched each repository successfully
    # (epoch seconds, by common dir), and each remote's last successful ls-remote listing (by
    # common dir, then remote), so a run that skips a recent repository still judges its
    # upstreams by what was listed. herdrmap fetches with --no-write-fetch-head, so this is
    # where its own fetches are remembered. With a path it is kept in that JSON file between
    # runs (an unreadable file is ignored, a failed write only logs); without one, for this run
    # only. Thread-safe.
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._loaded = path is None
        self._times: dict[str, float] = {}
        self._listings: dict[str, dict[str, RemoteListing]] = {}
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
        listed = document.get(_LISTED_KEY)
        if isinstance(listed, dict):
            self._listings = {
                common: listings
                for common, remotes in listed.items()
                if isinstance(common, str) and (listings := _listings_from(remotes))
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

    def listings(self, common: Path) -> dict[str, RemoteListing]:
        # Each remote's last successful listing for the repository, by remote.
        with self._lock:
            self._load()
            return dict(self._listings.get(str(common), {}))

    def record_listing(self, common: Path, remote: str, listing: RemoteListing) -> None:
        with self._lock:
            self._load()
            self._listings.setdefault(str(common), {})[remote] = listing
            self._changed = True

    def save(self) -> None:
        # Writes the file when a fetch or a listing was recorded since the last save.
        with self._lock:
            if self._path is None or not self._changed:
                return
            times = dict(self._times)
            listed = {
                common: {
                    remote: {"listed_at": listing.listed_at, "heads": listing.heads}
                    for remote, listing in remotes.items()
                }
                for common, remotes in self._listings.items()
            }
            self._changed = False
        write_json_atomically(
            self._path, {"version": _RECORD_VERSION, "fetched": times, _LISTED_KEY: listed}
        )


def _listings_from(remotes: object) -> dict[str, RemoteListing]:
    # The readable listings of one repository in the file; anything malformed is left out.
    if not isinstance(remotes, dict):
        return {}
    found: dict[str, RemoteListing] = {}
    for remote, entry in remotes.items():
        if not isinstance(remote, str) or not isinstance(entry, dict):
            continue
        listed_at = entry.get("listed_at")
        heads = entry.get("heads")
        if not isinstance(listed_at, int | float) or not isinstance(heads, dict):
            continue
        found[remote] = RemoteListing(
            listed_at=float(listed_at),
            heads={
                branch: commit
                for branch, commit in heads.items()
                if isinstance(branch, str) and isinstance(commit, str)
            },
        )
    return found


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
