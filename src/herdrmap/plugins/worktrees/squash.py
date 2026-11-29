from __future__ import annotations

import json
import threading
from pathlib import Path

from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.cache_files import write_json_atomically
from herdrmap.plugins.worktrees.models import MergedBy
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# At most this many commits on the default branch since a branch's merge base are compared
# with the branch; past it, whether the branch was squash-merged is unknown (never "no").
SQUASH_SCAN_COMMIT_LIMIT = 2000
# The cache file keeps at most this many patch-ids; past it, only those the run used stay.
PATCH_ID_CACHE_LIMIT = 200_000
# 2: whole changes are read with `git diff-tree` and pinned options, and a change without a
# patch-id is recorded as such; version 1 files are ignored.
_CACHE_VERSION = 2


def default_patch_id_cache_path() -> Path:
    return Path.home() / ".herdrmap" / "cache" / "patch_ids.json"


def _string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)
    }


class PatchIdCache:
    # Patch-ids of single commits (by commit) and of a branch's whole change (by
    # "<merge base>..<tip>"). Both are fixed by the commits they name, so an entry never goes
    # stale. With a path they are kept in that JSON file between runs (an unreadable file is
    # ignored, a failed write only logs); without one, for this run only. The patch-ids of the
    # default branch since a merge base are also kept for the run, by (repository, base tip,
    # merge base) until the next save; a read that failed is not kept, so a later call tries
    # again. Thread-safe; each repository's commits are read by one thread at a time.
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._loaded = path is None
        self._commits: dict[str, str] = {}
        self._changes: dict[str, str] = {}
        self._used: set[str] = set()
        self._changed = False
        self._repository_locks: dict[Path, threading.Lock] = {}
        self._base_ids: dict[tuple[Path, str, str], frozenset[str] | None] = {}

    def _load(self) -> None:
        # Called with the lock held.
        if self._loaded or self._path is None:
            return
        self._loaded = True
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return
        if not isinstance(document, dict) or document.get("version") != _CACHE_VERSION:
            return
        self._commits = _string_map(document.get("commits"))
        self._changes = _string_map(document.get("changes"))

    def _repository_lock(self, common: Path) -> threading.Lock:
        with self._lock:
            return self._repository_locks.setdefault(common, threading.Lock())

    def change_patch_id(self, common: Path, merge_base: str, tip: str) -> str | None:
        # The patch-id of the branch's change since its merge base; "" when it changes nothing.
        key = f"{merge_base}..{tip}"
        with self._lock:
            self._load()
            cached = self._changes.get(key)
            if cached is not None:
                self._used.add(key)
                return cached
        patch_id = git.diff_patch_id(common, merge_base, tip)
        if patch_id is not None:
            with self._lock:
                self._changes[key] = patch_id
                self._used.add(key)
                self._changed = True
        return patch_id

    def base_patch_ids(self, common: Path, base_tip: str, merge_base: str) -> frozenset[str] | None:
        # The patch-ids of the non-merge commits from `merge_base` to `base_tip`; None when
        # git cannot tell or there are more than SQUASH_SCAN_COMMIT_LIMIT of them.
        run_key = (common, base_tip, merge_base)
        with self._lock:
            if run_key in self._base_ids:
                return self._base_ids[run_key]
        patch_ids = self.range_patch_ids(common, merge_base, base_tip)
        if patch_ids is None:
            return None
        found = frozenset(
            patch_id
            for patch_id in patch_ids
            if patch_id and patch_id != git.UNIDENTIFIABLE_PATCH_ID
        )
        with self._lock:
            self._base_ids[run_key] = found
        return found

    def range_patch_ids(self, common: Path, start: str, end: str) -> list[str] | None:
        # The patch-id of each non-merge commit from `start` to `end` ("" for one that changes
        # nothing, UNIDENTIFIABLE_PATCH_ID for a change without one); None when git cannot tell or there are more than SQUASH_SCAN_COMMIT_LIMIT.
        with self._repository_lock(common):
            commits = git.commits_between(common, start, end, SQUASH_SCAN_COMMIT_LIMIT)
            if commits is None:
                return None
            if len(commits) > SQUASH_SCAN_COMMIT_LIMIT:
                logger.debug(
                    f"squash check skipped in {common}: more than {SQUASH_SCAN_COMMIT_LIMIT} "
                    f"commits from {start[:12]} to {end[:12]}"
                )
                return None
            with self._lock:
                self._load()
                unread = [commit for commit in commits if commit not in self._commits]
            read = git.commit_patch_ids(common, unread) if unread else {}
            if read is None:
                return None
            with self._lock:
                self._commits.update(read)
                self._used.update(commits)
                self._changed = self._changed or bool(read)
                return [self._commits[commit] for commit in commits]

    def save(self) -> None:
        # Writes the file when anything new was read since the last save. Past
        # PATCH_ID_CACHE_LIMIT entries only the ones used since then are kept. Starts a new
        # round: what was used, and the base patch-ids kept for the run, are forgotten, so a
        # long-running caller (the page) neither grows without limit nor keeps stale bases.
        with self._lock:
            used = self._used
            self._used = set()
            self._base_ids = {}
            if self._path is None or not self._changed:
                return
            commits, changes = dict(self._commits), dict(self._changes)
            if len(commits) + len(changes) > PATCH_ID_CACHE_LIMIT:
                commits = {key: value for key, value in commits.items() if key in used}
                changes = {key: value for key, value in changes.items() if key in used}
                self._commits, self._changes = dict(commits), dict(changes)
            self._changed = False
        write_json_atomically(
            self._path, {"version": _CACHE_VERSION, "commits": commits, "changes": changes}
        )


def squash_state(
    common: Path,
    tip: str,
    bases: dict[str, str],
    cache: PatchIdCache,
    history: git.History | None = None,
) -> tuple[bool | None, MergedBy | None, str | None]:
    # Whether the branch at `tip` (a commit on none of the bases, given as ref -> commit) was
    # merged into one of them by copying its changes, compared by patch-id (exact matches
    # only) with the base's commits since the merge base, with the ref it matched:
    # (True, NO_CHANGES, ref) when it changes nothing since the merge base;
    # (True, SQUASH, ref) when its whole change since the merge base is one base commit;
    # (True, REBASE, ref) when each of its own commits is a base commit (a rebase merge);
    # (False, None, None) when every base was read and none matched; else unknown,
    # (None, None, None): an error, a timeout, more commits than the limit, or a change of
    # the branch's (whole or in one of its commits) that has no patch-id. Reads only; merge
    # bases go through `history` (git itself unless a cache is given).
    reader = history if history is not None else git.LIVE_HISTORY
    unknown = False
    for ref, base_tip in bases.items():
        merge_base = reader.merge_base(common, tip, base_tip)
        if merge_base == "":
            # Unrelated histories: nothing on this base can be the branch's change.
            continue
        change = cache.change_patch_id(common, merge_base, tip) if merge_base else None
        if merge_base is None or change is None:
            unknown = True
            continue
        if not change:
            return True, MergedBy.NO_CHANGES, ref
        own_ids = cache.range_patch_ids(common, merge_base, tip)
        if (
            own_ids is None
            or change == git.UNIDENTIFIABLE_PATCH_ID
            or git.UNIDENTIFIABLE_PATCH_ID in own_ids
        ):
            unknown = True
            continue
        base_ids = cache.base_patch_ids(common, base_tip, merge_base)
        if base_ids is None:
            unknown = True
            continue
        if change in base_ids:
            return True, MergedBy.SQUASH, ref
        changing = [patch_id for patch_id in own_ids if patch_id]
        if changing and all(patch_id in base_ids for patch_id in changing):
            return True, MergedBy.REBASE, ref
    return (None, None, None) if unknown else (False, None, None)
