from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.cache_files import write_json_atomically
from herdrmap.plugins.worktrees.models import MergedBy
from herdrmap.plugins.worktrees.squash import PatchIdCache, squash_state
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# The cache file keeps at most this many facts; past it, only those the run used stay.
COMMIT_FACT_CACHE_LIMIT = 200_000
_CACHE_VERSION = 1
_COMMIT_ID_LENGTHS = frozenset({40, 64})
_HEX_DIGITS = frozenset("0123456789abcdef")
_MERGE_BASES = "merge_bases"
_ANCESTRY = "ancestry"
_AHEAD = "ahead"
_BEHIND = "behind"
_UNPUSHED = "unpushed"
_SQUASH = "squash"
# What can give a commit other parents than the ones it names: a shallow clone (deepening
# it reveals more history), grafts and replace refs. A repository with any of them is read
# from git every time.
_HISTORY_ENVIRONMENT = ("GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE")
_SHALLOW_FILE = "shallow"
_GRAFTS_FILE = Path("info") / "grafts"
_REPLACE_REFS_FOLDER = Path("refs") / "replace"
_PACKED_REFS_FILE = "packed-refs"
_PACKED_REPLACE_REF = b" refs/replace/"
_REFTABLE_FOLDER = "reftable"

type SquashVerdict = tuple[bool | None, MergedBy | None, str | None]


def default_commit_fact_cache_path() -> Path:
    return Path.home() / ".herdrmap" / "cache" / "commit_facts.json"


def _is_commit_id(value: str) -> bool:
    return len(value) in _COMMIT_ID_LENGTHS and _HEX_DIGITS.issuperset(value)


def _key(*commits: str) -> str | None:
    # Facts are kept only under full commit ids, never under a ref name, which can move.
    return " ".join(commits) if all(_is_commit_id(commit) for commit in commits) else None


def _history_is_fixed(common: Path) -> bool:
    # Whether each commit's history in this repository is fixed by its id; False when that
    # cannot be told.
    if any(name in os.environ for name in _HISTORY_ENVIRONMENT):
        return False
    try:
        if any(
            (common / name).exists() for name in (_SHALLOW_FILE, _GRAFTS_FILE, _REFTABLE_FOLDER)
        ):
            return False
        replace_refs = common / _REPLACE_REFS_FOLDER
        if replace_refs.is_dir() and any(replace_refs.iterdir()):
            return False
        packed_refs = common / _PACKED_REFS_FILE
        return not (packed_refs.is_file() and _PACKED_REPLACE_REF in packed_refs.read_bytes())
    except OSError:
        return False


def _squash_verdict(value: object) -> SquashVerdict | None:
    if not isinstance(value, list) or len(value) != 3:
        return None
    merged, merged_by, matched_ref = value
    if not isinstance(merged, bool):
        return None
    if merged_by is not None and merged_by not in {kind.value for kind in MergedBy}:
        return None
    if matched_ref is not None and not isinstance(matched_ref, str):
        return None
    return merged, MergedBy(merged_by) if merged_by is not None else None, matched_ref


def _section[Value](document: dict[str, object], name: str, kind: type) -> dict[str, Value]:
    section = document.get(name)
    if not isinstance(section, dict):
        return {}
    return {
        key: value
        for key, value in section.items()
        if isinstance(key, str)
        and isinstance(value, kind)
        and not (kind is int and isinstance(value, bool))
    }


class CommitFactCache:
    # Answers fixed by the commits they name, so an entry never goes stale: merge bases and
    # ancestry (by the two commits), how many commits a tip has that none of the bases has and
    # how many of the bases' it lacks (by the tip and the bases' commits), how many it has
    # that none of the excluded commits has (unpushed: by the tip and a digest of the
    # excluded commits, which can be many) and squash verdicts (by the tip and the bases' refs and
    # commits; only "merged" and "not merged", never unknown). Working-tree state is never
    # kept. With a path they are kept in that JSON file between runs (an unreadable file or a
    # wrong-typed entry is ignored, a failed write only logs); without one, for this run only.
    # A repository whose history can change under a commit id (shallow, grafts, replace refs)
    # is always asked of git. A read that failed is not kept. Thread-safe.
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._loaded = path is None
        self._merge_bases: dict[str, str] = {}
        self._ancestry: dict[str, bool] = {}
        self._ahead: dict[str, int] = {}
        self._behind: dict[str, int] = {}
        self._unpushed: dict[str, int] = {}
        self._squash: dict[str, SquashVerdict] = {}
        self._used: set[str] = set()
        self._changed = False
        self._fixed_history: dict[Path, bool] = {}

    def _read_file(self) -> None:
        # Adds the file's entries to the ones in memory, in place (the dicts are never replaced,
        # so a caller holding one never writes into a dropped copy); an entry already in memory
        # stays. Called with the lock held.
        if self._path is None:
            return
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, json.JSONDecodeError:
            return
        if not isinstance(document, dict) or document.get("version") != _CACHE_VERSION:
            return
        for section, read in (
            (self._merge_bases, _section(document, _MERGE_BASES, str)),
            (self._ancestry, _section(document, _ANCESTRY, bool)),
            (self._ahead, _section(document, _AHEAD, int)),
            (self._behind, _section(document, _BEHIND, int)),
            (self._unpushed, _section(document, _UNPUSHED, int)),
        ):
            for key, value in read.items():
                section.setdefault(key, value)
        squash_section = document.get(_SQUASH)
        if isinstance(squash_section, dict):
            for key, value in squash_section.items():
                verdict = _squash_verdict(value)
                if isinstance(key, str) and verdict is not None:
                    self._squash.setdefault(key, verdict)

    def _load(self) -> None:
        # Called with the lock held.
        if self._loaded:
            return
        self._loaded = True
        self._read_file()

    def keeps(self, common: Path) -> bool:
        # Whether facts about this repository's commits are kept (its history is fixed by
        # commit ids).
        with self._lock:
            fixed = self._fixed_history.get(common)
        if fixed is None:
            fixed = _history_is_fixed(common)
            with self._lock:
                self._fixed_history[common] = fixed
        return fixed

    def _recall[Value](self, section: dict[str, Value], key: str) -> Value | None:
        with self._lock:
            self._load()
            value = section.get(key)
            if value is not None:
                self._used.add(key)
            return value

    def _remember[Value](self, section: dict[str, Value], key: str, value: Value) -> None:
        with self._lock:
            self._load()
            section[key] = value
            self._used.add(key)
            self._changed = True

    def merge_base(self, common: Path, tip: str, base: str) -> str | None:
        # git.merge_base: "" when the histories share none, None when git cannot tell.
        key = _key(tip, base)
        if key is None or not self.keeps(common):
            return git.merge_base(common, tip, base)
        cached = self._recall(self._merge_bases, key)
        if cached is not None:
            return cached
        found = git.merge_base(common, tip, base)
        if found is not None:
            self._remember(self._merge_bases, key, found)
        return found

    def is_ancestor(self, common: Path, commit: str, descendant: str) -> bool:
        # git.is_ancestor: False also when git cannot tell (and then nothing is kept).
        key = _key(commit, descendant)
        if key is None or not self.keeps(common):
            return git.is_ancestor(common, commit, descendant)
        cached = self._recall(self._ancestry, key)
        if cached is not None:
            return cached
        found = git.ancestry(common, commit, descendant)
        if found is not None:
            self._remember(self._ancestry, key, found)
        return found is True

    def _ahead_key(self, common: Path, tip: str, base_commits: list[str]) -> str | None:
        key = _key(tip, *sorted(set(base_commits)))
        return key if key is not None and self.keeps(common) else None

    def known_ahead(self, common: Path, tip: str, base_commits: list[str]) -> int | None:
        # How many commits `tip` has that none of `base_commits` has, when it is kept.
        key = self._ahead_key(common, tip, base_commits)
        return self._recall(self._ahead, key) if key is not None else None

    def record_ahead(self, common: Path, tip: str, base_commits: list[str], count: int) -> None:
        key = self._ahead_key(common, tip, base_commits)
        if key is not None:
            self._remember(self._ahead, key, count)

    def ahead(self, common: Path, tip: str, base_commits: list[str]) -> int | None:
        # The count from the cache, else from git (git.commits_ahead); None when git cannot
        # tell.
        known = self.known_ahead(common, tip, base_commits)
        if known is not None:
            return known
        commits = git.commits_ahead(common, tip, base_commits)
        if commits is None:
            return None
        self.record_ahead(common, tip, base_commits, len(commits))
        return len(commits)

    def known_behind(self, common: Path, tip: str, base_commits: list[str]) -> int | None:
        # How many commits of `base_commits` `tip` lacks, when it is kept.
        key = self._ahead_key(common, tip, base_commits)
        return self._recall(self._behind, key) if key is not None else None

    def record_behind(self, common: Path, tip: str, base_commits: list[str], count: int) -> None:
        key = self._ahead_key(common, tip, base_commits)
        if key is not None:
            self._remember(self._behind, key, count)

    def behind(self, common: Path, tip: str, base_commits: list[str]) -> int | None:
        # The count from the cache, else from git (git.commits_behind); None when git cannot
        # tell.
        known = self.known_behind(common, tip, base_commits)
        if known is not None:
            return known
        count = git.commits_behind(common, tip, base_commits)
        if count is not None:
            self.record_behind(common, tip, base_commits, count)
        return count

    def _unpushed_key(self, common: Path, tip: str, excluded: list[str]) -> str | None:
        # The tip and a digest of the sorted excluded commits (all remote-tracking branches
        # and trunk: too many to name in a key).
        commits = sorted(set(excluded))
        if _key(tip, *commits) is None or not self.keeps(common):
            return None
        digest = hashlib.sha256(" ".join(commits).encode("ascii")).hexdigest()
        return f"{tip} {digest}"

    def known_unpushed(self, common: Path, tip: str, excluded: list[str]) -> int | None:
        # How many commits reachable from `tip` none of `excluded` reaches, when it is kept.
        key = self._unpushed_key(common, tip, excluded)
        return self._recall(self._unpushed, key) if key is not None else None

    def record_unpushed(self, common: Path, tip: str, excluded: list[str], count: int) -> None:
        key = self._unpushed_key(common, tip, excluded)
        if key is not None:
            self._remember(self._unpushed, key, count)

    def unpushed(self, common: Path, tip: str, excluded: list[str]) -> int | None:
        # The count from the cache, else from git (git.unpushed_counts); None when git cannot
        # tell.
        known = self.known_unpushed(common, tip, excluded)
        if known is not None:
            return known
        counts = git.unpushed_counts(common, [tip], excluded)
        if counts is None or tip not in counts:
            return None
        self.record_unpushed(common, tip, excluded, counts[tip])
        return counts[tip]

    def squash_state(
        self, common: Path, tip: str, bases: dict[str, str], patch_ids: PatchIdCache
    ) -> SquashVerdict:
        # squash.squash_state, kept when it is settled (merged or not merged).
        key = _key(tip, *bases.values())
        if key is None or not self.keeps(common):
            return squash_state(common, tip, bases, patch_ids, self)
        verdict_key = f"{tip} " + " ".join(f"{ref}={commit}" for ref, commit in bases.items())
        cached = self._recall(self._squash, verdict_key)
        if cached is not None:
            return cached
        verdict = squash_state(common, tip, bases, patch_ids, self)
        if verdict[0] is not None:
            self._remember(self._squash, verdict_key, verdict)
        return verdict

    def _trim(self, used: set[str]) -> None:
        # Past COMMIT_FACT_CACHE_LIMIT entries only the ones used since the last save stay;
        # if that is still too many, the oldest (first kept) go until it fits. Called with the
        # lock held.
        sections: list[dict[str, Any]] = [
            self._merge_bases,
            self._ancestry,
            self._ahead,
            self._behind,
            self._unpushed,
            self._squash,
        ]
        if sum(len(section) for section in sections) <= COMMIT_FACT_CACHE_LIMIT:
            return
        for section in sections:
            for key in [key for key in section if key not in used]:
                del section[key]
        excess = sum(len(section) for section in sections) - COMMIT_FACT_CACHE_LIMIT
        for section in sections:
            if excess <= 0:
                break
            oldest = list(section)[:excess]
            for key in oldest:
                del section[key]
            excess -= len(oldest)

    def save(self) -> None:
        # Writes the file when anything new was kept since the last save, merged with what
        # the file holds now (another herdrmap may have saved since this one read it). Starts a
        # new round: what was used, and which repositories have a fixed history, are forgotten.
        with self._lock:
            used = self._used
            self._used = set()
            self._fixed_history = {}
            if self._path is None or not self._changed:
                return
            self._read_file()
            self._trim(used)
            document = {
                "version": _CACHE_VERSION,
                _MERGE_BASES: dict(self._merge_bases),
                _ANCESTRY: dict(self._ancestry),
                _AHEAD: dict(self._ahead),
                _BEHIND: dict(self._behind),
                _UNPUSHED: dict(self._unpushed),
                _SQUASH: {
                    key: [merged, merged_by.value if merged_by is not None else None, matched]
                    for key, (merged, merged_by, matched) in self._squash.items()
                },
            }
            self._changed = False
        write_json_atomically(self._path, document)
