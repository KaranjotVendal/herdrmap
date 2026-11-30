from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from herdrmap.core.models import Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.fetch import RefreshFailure, refresh_repository
from herdrmap.plugins.worktrees.fetch_record import FetchRecord
from herdrmap.plugins.worktrees.ignored import precious_paths
from herdrmap.plugins.worktrees.inventory import (
    RemovalRead,
    VerdictSettings,
    WorktreeListings,
    comparison_for,
    configured_trunks,
    discover_repositories,
    is_inside,
    local_folder,
    read_for_removal,
)
from herdrmap.plugins.worktrees.models import (
    FolderReason,
    FolderVerdict,
    GitWorktree,
    MergedBy,
    Owner,
    PreciousFile,
    RemovalOutcome,
    RemovalPlan,
    RemovalRefusal,
    Worktree,
)
from herdrmap.plugins.worktrees.sizes import measure_within
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.plugins.worktrees.verdicts import with_ignored_files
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
    trunks: Mapping[Path, str] | None,
    verdict_settings: VerdictSettings,
) -> RemovalRead | None:
    # The worktree at `folder`: from the repository holding it, or, when its folder is gone,
    # from any repository herdrmap knows (the terminals', the roots' and the app folder's)
    # that still lists it. Read live, with no cache at all (no commit facts, patch-ids only
    # for this run), and only that worktree in full.
    if folder.is_dir():
        common = git.common_dir(folder)
        candidates = [common] if common is not None else []
    else:
        candidates = discover_repositories(terminals, roots, live_only=False, checkouts=checkouts)
    for common in candidates:
        found = read_for_removal(
            common,
            folder,
            terminals,
            patch_ids=PatchIdCache(),
            trunks=trunks,
            verdict_settings=verdict_settings,
        )
        if found is not None:
            return found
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


def _folder_verdict(
    worktree: Worktree,
    files: list[str] | None,
    unpushed: list[str] | None,
    precious: list[str] | None,
) -> tuple[FolderVerdict, FolderReason | None]:
    # The folder verdict, judged with the ignored files and with the lists the summary shows,
    # so what rm prints is what it decided on (a change between the reads keeps the folder).
    verdict, reason = with_ignored_files(worktree.folder_verdict, worktree.folder_reason, precious)
    if verdict not in {FolderVerdict.SAFE, FolderVerdict.ASK}:
        return verdict, reason
    if files is None or unpushed is None:
        return FolderVerdict.KEEP, FolderReason.UNKNOWN
    if files:
        return FolderVerdict.KEEP, FolderReason.UNCOMMITTED
    if unpushed:
        return FolderVerdict.KEEP, FolderReason.UNPUSHED
    return verdict, reason


def _refusal(worktree: Worktree, live_owners: list[Owner]) -> RemovalRefusal | None:
    if worktree.is_main:
        return RemovalRefusal.MAIN_WORKTREE
    if worktree.missing:
        return RemovalRefusal.MISSING
    if live_owners:
        return RemovalRefusal.LIVE_SESSION
    if worktree.folder_verdict is FolderVerdict.KEEP:
        return RemovalRefusal.UNSAFE
    return None


def _ignored_files(
    folder: Path, rebuildable: tuple[str, ...]
) -> tuple[list[PreciousFile] | None, list[str] | None]:
    # The worktree's ignored paths, read live: the precious ones with their sizes, and the
    # rebuildable ones by name. Both None when git could not read them.
    ignored = git.ignored_paths(folder)
    if ignored is None:
        return None, None
    precious = precious_paths(ignored, rebuildable)
    sizes = measure_within([folder / path.rstrip("/") for path in precious])
    precious_set = set(precious)
    return (
        [
            PreciousFile(path=path, size_kib=sizes.get(folder / path.rstrip("/")))
            for path in precious
        ],
        [path for path in ignored if path not in precious_set],
    )


def plan_removal(
    path: Path,
    terminals: list[Terminal],
    roots: list[Path] | None = None,
    checkouts: list[Path] | None = None,
    trunks: Mapping[Path, str] | None = None,
    verdict_settings: VerdictSettings | None = None,
    *,
    read_ignored: bool = True,
) -> RemovalPlan | None:
    """What removing the worktree at `path` would lose and whether it may go ahead; None when
    no repository herdrmap can find lists `path` as a worktree. Reads only, and everything
    live (no cache). It goes ahead without --force when its folder verdict is safe or ask; a
    branch that is pushed but not merged does not hold its folder back. Anything git cannot
    read is kept as unknown (None) and makes the removal unsafe. `verdict_settings` give the
    time now and worktree_rebuildable (the defaults without them). Without `read_ignored`
    the ignored files are neither listed nor measured (both shown as none): for a first plan
    that only decides whether a refresh is worth it, never for one rm acts on."""
    folder = path.expanduser().resolve()
    settings = verdict_settings or VerdictSettings(now=datetime.now(tz=UTC))
    found = _find_worktree(folder, terminals, roots or [], checkouts or [], trunks, settings)
    if found is None:
        return None
    worktree = found.worktree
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
    always_refused = worktree.is_main or worktree.missing or bool(live_owners)
    precious, rebuildable = (
        _ignored_files(folder, settings.rebuildable)
        if read_ignored and not always_refused
        else ([], [])
    )
    precious_names = [entry.path for entry in precious] if precious is not None else None
    verdict, reason = _folder_verdict(worktree, files, found.unpushed_commits, precious_names)
    worktree = worktree.model_copy(
        update={
            "precious_ignored": precious_names,
            "folder_verdict": verdict,
            "folder_reason": reason,
        }
    )
    kept_because = _branch_kept_because(worktree, git.list_worktrees(worktree.common_dir))
    return RemovalPlan(
        worktree=worktree,
        uncommitted_files=files,
        unmerged_commits=unmerged,
        unpushed_commits=found.unpushed_commits,
        precious_files=precious,
        rebuildable_ignored=rebuildable,
        delete_branch=worktree.branch is not None and kept_because is None,
        branch_kept_because=kept_because,
        live_owners=live_owners,
        refusal=_refusal(worktree, live_owners),
    )


def needs_ignored_agreement(plan: RemovalPlan) -> bool:
    """Whether removing the folder needs a yes for its ignored files, which
    `git worktree remove` deletes with it: it holds precious ones, or git could not read
    them (so it may)."""
    return plan.precious_files is None or bool(plan.precious_files)


def execute_removal(
    plan: RemovalPlan, *, force: bool, delete_precious: bool = False
) -> RemovalOutcome:
    """Removes the worktree with `git worktree remove` (never by deleting the folder; git
    deletes its ignored files with it), then its branch with `git branch -d` when the plan
    says it is merged. The caller has already checked the plan's refusal and asked the
    person, also about its precious or unreadable ignored files (`delete_precious`)."""
    if plan.refusal in {
        RemovalRefusal.MAIN_WORKTREE,
        RemovalRefusal.LIVE_SESSION,
        RemovalRefusal.MISSING,
    }:
        raise ValueError(f"refusing to remove {plan.worktree.path}: {plan.refusal}")
    if plan.refusal is RemovalRefusal.UNSAFE and not force:
        raise ValueError(f"refusing to remove {plan.worktree.path} without force")
    if needs_ignored_agreement(plan) and not delete_precious:
        raise ValueError(f"refusing to delete the ignored files of {plan.worktree.path}")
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
