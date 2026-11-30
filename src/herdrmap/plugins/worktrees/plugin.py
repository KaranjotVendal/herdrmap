from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import typer

from herdrmap.core.models import Badge, BadgeTone, PluginContribution, Settings, Terminal
from herdrmap.data.app_worktrees import app_worktree_folder
from herdrmap.plugins.worktrees.cli import create_command_group
from herdrmap.plugins.worktrees.commit_facts import (
    CommitFactCache,
    default_commit_fact_cache_path,
)
from herdrmap.plugins.worktrees.fetch_record import FetchRecord, default_fetch_record_path
from herdrmap.plugins.worktrees.inventory import (
    VerdictSettings,
    WorktreeListings,
    app_worktree_checkouts,
    configured_trunks,
    describe_scans,
    discover_repositories,
    is_inside,
    local_folder,
    owned_paths,
    scan_repositories,
)
from herdrmap.plugins.worktrees.models import SessionWorktree, Worktree
from herdrmap.plugins.worktrees.render import branch_text
from herdrmap.plugins.worktrees.sizes import SizeCache, default_size_cache_path
from herdrmap.plugins.worktrees.squash import PatchIdCache, default_patch_id_cache_path

PLUGIN_NAME = "worktree"
# map, show and page reuse what they read about worktrees for this long while the set of
# worktrees holding a session stays the same (the page asks every few seconds).
CONTRIBUTION_TTL_SECONDS = 10.0


def _badge(worktree: Worktree) -> Badge:
    # "<branch> · N uncommitted" (warn) or "<branch> · clean", with the branch as `short` and
    # the rest as `detail` so the page shortens only the branch; just the branch when git could
    # not count the files.
    branch = branch_text(worktree)
    if worktree.uncommitted is None:
        return Badge(label=branch, tone=BadgeTone.NEUTRAL)
    detail = f"{worktree.uncommitted} uncommitted" if worktree.uncommitted else "clean"
    return Badge(
        label=f"{branch} \u00b7 {detail}",
        short=branch,
        detail=detail,
        tone=BadgeTone.WARN if worktree.uncommitted else BadgeTone.NEUTRAL,
    )


def _session_worktree(worktree: Worktree) -> SessionWorktree:
    return SessionWorktree(
        path=str(worktree.path),
        repo=worktree.repo,
        branch=worktree.branch,
        is_main=worktree.is_main,
        uncommitted=worktree.uncommitted,
        ahead=worktree.ahead,
        merged=worktree.merged,
        folder_verdict=worktree.folder_verdict,
        branch_verdict=worktree.branch_verdict,
        trunk=worktree.trunk,
        last_commit_at=worktree.last_commit_at,
    )


class WorktreePlugin:
    # Links each session to the git worktree its folder is in (session extras and a card
    # badge), and adds `herdrmap worktree ls` and `herdrmap worktree rm`.
    def __init__(
        self,
        settings: Settings,
        *,
        size_cache_path: Path | None = None,
        fetch_record_path: Path | None = None,
        patch_id_cache_path: Path | None = None,
        commit_fact_cache_path: Path | None = None,
        gh_binary: str = "gh",
        contribution_ttl: float = CONTRIBUTION_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    ) -> None:
        self._roots = list(settings.worktree_roots)
        self._scan_app_folder = settings.scan_app_worktree_folder
        self._app_folder = settings.app_worktree_folder
        self._fetch_by_default = settings.worktree_fetch
        # worktree_trunks by the main worktree's resolved path, as git lists it.
        self._trunks = {
            path.expanduser().resolve(): branch for path, branch in settings.worktree_trunks.items()
        }
        self._stale_days = settings.worktree_stale_days
        self._rebuildable = tuple(settings.worktree_rebuildable)
        self._wall_clock = wall_clock
        self._size_cache_path = size_cache_path
        self._fetch_record_path = fetch_record_path
        self._patch_ids = PatchIdCache(patch_id_cache_path or default_patch_id_cache_path())
        self._commit_facts = CommitFactCache(
            commit_fact_cache_path or default_commit_fact_cache_path()
        )
        self._gh_binary = gh_binary
        self._contribution_ttl = contribution_ttl
        self._clock = clock
        self._cache_lock = threading.Lock()
        self._cached_paths: frozenset[Path] | None = None
        self._cached_at = 0.0
        self._cached_worktrees: list[Worktree] = []

    def _verdict_settings(self) -> VerdictSettings:
        return VerdictSettings(
            now=self._wall_clock(), stale_days=self._stale_days, rebuildable=self._rebuildable
        )

    @property
    def name(self) -> str:
        return PLUGIN_NAME

    def contribute(self, terminals: list[Terminal]) -> PluginContribution:
        # Only the repositories holding the terminals' own folders are read here, and only the
        # worktrees that hold a terminal are read in full (reused for a few seconds). Never
        # fetches: only `worktree ls --fetch` and `worktree rm` do.
        worktrees = self._owned_worktrees(terminals)
        extras: dict[str, object] = {}
        badges: dict[str, list[Badge]] = {}
        for terminal in terminals:
            folder = local_folder(terminal)
            if folder is None:
                continue
            holders = [worktree for worktree in worktrees if is_inside(folder, worktree.path)]
            if not holders:
                continue
            worktree = max(holders, key=lambda holder: len(holder.path.parts))
            extras[terminal.address] = _session_worktree(worktree).model_dump(mode="json")
            badges[terminal.address] = [_badge(worktree)]
        return PluginContribution.model_validate({"extras": extras, "badges": badges})

    def _owned_worktrees(self, terminals: list[Terminal]) -> list[Worktree]:
        # The worktree lists decide whether the last answer can be reused; the default branch,
        # the status and the merge state are read only when it cannot. Facts fixed by commit
        # ids come from the commit fact cache; the status is read live.
        listings = WorktreeListings()
        common_dirs = discover_repositories(terminals, [], live_only=False, listings=listings)
        paths = owned_paths(common_dirs, terminals, listings)
        with self._cache_lock:
            now = self._clock()
            if paths == self._cached_paths and now - self._cached_at < self._contribution_ttl:
                return self._cached_worktrees
        scans = scan_repositories(
            common_dirs,
            terminals,
            listings=listings,
            history=self._commit_facts,
            trunks_by_common=configured_trunks(common_dirs, self._trunks, listings),
        )
        worktrees = describe_scans(
            scans,
            owned_only=True,
            patch_ids=self._patch_ids,
            commit_facts=self._commit_facts,
            verdict_settings=self._verdict_settings(),
        )
        self._patch_ids.save()
        self._commit_facts.save()
        with self._cache_lock:
            self._cached_paths, self._cached_at, self._cached_worktrees = paths, now, worktrees
        return worktrees

    def _checkouts(self) -> list[Path]:
        # The worktree folders in the terminal app's worktree folder, unless turned off.
        if not self._scan_app_folder:
            return []
        return app_worktree_checkouts(self._app_folder or app_worktree_folder())

    def command_group(self) -> typer.Typer:
        return create_command_group(
            roots=lambda: self._roots,
            checkouts=self._checkouts,
            size_cache=lambda: SizeCache(self._size_cache_path or default_size_cache_path()),
            patch_ids=lambda: self._patch_ids,
            commit_facts=lambda: self._commit_facts,
            fetch_record=lambda: FetchRecord(
                self._fetch_record_path or default_fetch_record_path()
            ),
            gh_binary=self._gh_binary,
            fetch_by_default=self._fetch_by_default,
            trunks=self._trunks,
            verdict_settings=self._verdict_settings,
        )


def create_plugin(settings: Settings) -> WorktreePlugin:
    """The "herdrmap.plugins" entry point."""
    return WorktreePlugin(settings)
