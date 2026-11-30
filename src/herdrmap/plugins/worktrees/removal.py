from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from herdrmap.core.models import Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.fetch import RefreshFailure, refresh_repository
from herdrmap.plugins.worktrees.fetch_record import FetchRecord
from herdrmap.plugins.worktrees.inventory import (
    WorktreeListings,
    comparison_for,
    configured_trunks,
    discover_repositories,
    is_inside,
    local_folder,
    worktrees_of,
)
from herdrmap.plugins.worktrees.models import (
    GitWorktree,
    MergedBy,
    Owner,
    RemovalOutcome,
    RemovalPlan,
    RemovalRefusal,
    Worktree,
)
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def refresh_before_removal(
    worktree: Worktree,
    record: FetchRecord | None = None,
    announce: Callable[[list[str]], None] | None = None,
    trunks: Mapping[Path, str] | None = None,
) -> RefreshFailure | None:
    """Refresh the worktree's repository from its remote (fetch.refresh_repository: the
    default branch and the trunk when it differs, then the branch's upstream) so its plan can
    be decided on fresh refs. `trunks` is the worktree_trunks setting (by main worktree
    path). Why it failed; None when it succeeded or there was nothing to fetch."""
    common = worktree.common_dir
    configured = configured_trunks([common], trunks, WorktreeListings()).get(common)
    return refresh_repository(common, worktree.branch, record, announce, configured)


def _live_terminals_inside(path: Path, terminals: list[Terminal]) -> list[Owner]:
    # Every live terminal whose folder is anywhere inside the worktree.
    live_owners: list[Owner] = []
    for terminal in terminals:
        folder = local_folder(terminal)
        if terminal.state is TerminalState.LIVE and folder is not None and is_inside(folder, path):
            live_owners.append(Owner(address=terminal.address, name=terminal.name, live=True))
    return live_owners


def _find_worktree(
    folder: Path,
    terminals: list[Terminal],
    roots: list[Path],
    checkouts: list[Path],
    patch_ids: PatchIdCache,
    trunks: Mapping[Path, str] | None,
) -> Worktree | None:
    # The worktree at `folder`: from the repository holding it, or, when its folder is gone,
    # from any repository herdrmap knows (the terminals', the roots' and the app folder's)
    # that still lists it. Read live (no commit fact cache), and only that worktree in full.
    if folder.is_dir():
        common = git.common_dir(folder)
        candidates = [common] if common is not None else []
    else:
        candidates = discover_repositories(terminals, roots, live_only=False, checkouts=checkouts)
    for common in candidates:
        for worktree in worktrees_of(
            common, terminals, patch_ids=patch_ids, only=folder, trunks=trunks
        ):
            if worktree.path == folder:
                return worktree
    return None


def _branch_kept_because(worktree: Worktree, others: list[GitWorktree]) -> str | None:
    # Why the branch must stay even after the worktree goes; None when it may be deleted.
    if worktree.branch is None:
        return None
    if worktree.on_default_branch:
        return "it is the default branch"
    if any(other.branch == worktree.branch for other in others if other.path != worktree.path):
        return "it is checked out in another worktree"
    if worktree.merged is not True:
        return "it is not merged"
    if not git.git_sees_merged(worktree.common_dir, worktree.branch):
        # `git branch -d` would refuse it (a squash, rebase or pull request merge, or a merge
        # only on the remote), and herdrmap never uses -D.
        return "git does not see it as merged"
    return None


def _refusal(
    worktree: Worktree,
    live_owners: list[Owner],
    files: list[str] | None,
    unmerged: list[str] | None,
) -> RemovalRefusal | None:
    if worktree.is_main:
        return RemovalRefusal.MAIN_WORKTREE
    if worktree.missing:
        return RemovalRefusal.MISSING
    if live_owners:
        return RemovalRefusal.LIVE_SESSION
    if files is None or files or worktree.merged is not True or unmerged is None:
        return RemovalRefusal.UNSAFE
    return None


def plan_removal(
    path: Path,
    terminals: list[Terminal],
    roots: list[Path] | None = None,
    checkouts: list[Path] | None = None,
    patch_ids: PatchIdCache | None = None,
    trunks: Mapping[Path, str] | None = None,
) -> RemovalPlan | None:
    """What removing the worktree at `path` would lose and whether it may go ahead; None when
    no repository herdrmap can find lists `path` as a worktree. Reads only. Anything git cannot
    read is kept as unknown (None) and makes the removal unsafe."""
    folder = path.expanduser().resolve()
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    worktree = _find_worktree(
        folder, terminals, roots or [], checkouts or [], run_patch_ids, trunks
    )
    if worktree is None:
        return None
    files = None if worktree.missing else git.uncommitted_files(folder)
    default = comparison_for(
        worktree.common_dir, worktree.head, git.default_branch(worktree.common_dir)
    )
    tip = git.branch_ref(worktree.branch) if worktree.branch is not None else worktree.head
    unmerged: list[str] | None = []
    # A squash-merged branch's commits are listed too: their changes are on the default
    # branch, but the commits themselves are not.
    if worktree.merged_by is not MergedBy.GIT:
        unmerged = (
            git.commits_ahead(worktree.common_dir, tip, default.refs)
            if default is not None and tip is not None
            else None
        )
    live_owners = _live_terminals_inside(folder, terminals)
    kept_because = _branch_kept_because(worktree, git.list_worktrees(worktree.common_dir))
    run_patch_ids.save()
    return RemovalPlan(
        worktree=worktree,
        uncommitted_files=files,
        unmerged_commits=unmerged,
        delete_branch=worktree.branch is not None and kept_because is None,
        branch_kept_because=kept_because,
        live_owners=live_owners,
        refusal=_refusal(worktree, live_owners, files, unmerged),
    )


def execute_removal(plan: RemovalPlan, *, force: bool) -> RemovalOutcome:
    """Removes the worktree with `git worktree remove` (never by deleting the folder), then its
    branch with `git branch -d` when the plan says it is merged. The caller has already
    checked the plan's refusal and asked the person."""
    if plan.refusal in {
        RemovalRefusal.MAIN_WORKTREE,
        RemovalRefusal.LIVE_SESSION,
        RemovalRefusal.MISSING,
    }:
        raise ValueError(f"refusing to remove {plan.worktree.path}: {plan.refusal}")
    if plan.refusal is RemovalRefusal.UNSAFE and not force:
        raise ValueError(f"refusing to remove {plan.worktree.path} without force")
    worktree = plan.worktree
    removed, detail = git.remove_worktree(worktree.common_dir, worktree.path, force=force)
    if not removed:
        logger.warning(f"git worktree remove failed path={worktree.path}: {detail}")
        return RemovalOutcome(
            removed=False, message=detail, branch_deleted=False, branch_message=None
        )
    logger.info(f"worktree removed path={worktree.path} force={force}")
    if worktree.branch is None:
        return RemovalOutcome(
            removed=True, message="Worktree removed.", branch_deleted=False, branch_message=None
        )
    if not plan.delete_branch:
        return RemovalOutcome(
            removed=True,
            message="Worktree removed.",
            branch_deleted=False,
            branch_message=f"Branch {worktree.branch} kept: {plan.branch_kept_because}.",
        )
    deleted, branch_detail = git.delete_merged_branch(worktree.common_dir, worktree.branch)
    branch_message = (
        f"Branch {worktree.branch} deleted (merged)."
        if deleted
        else f"Branch {worktree.branch} kept: git branch -d refused: {branch_detail}"
    )
    return RemovalOutcome(
        removed=True,
        message="Worktree removed.",
        branch_deleted=deleted,
        branch_message=branch_message,
    )
