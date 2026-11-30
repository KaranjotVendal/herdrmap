from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    FolderReason,
    FolderVerdict,
    MergedBy,
    Worktree,
)


@dataclass(frozen=True)
class FolderFacts:
    # What decides a worktree folder's verdict. None means git could not read it.
    # `detached_commit_on_a_branch` is read only for a detached HEAD with unpushed commits:
    # whether its commit is on some local branch (it is then not lost with the folder).
    in_use: bool
    is_main: bool
    missing: bool
    uncommitted: int | None
    unpushed: int | None
    precious_ignored: list[str] | None
    detached: bool = False
    detached_commit_on_a_branch: bool | None = None


@dataclass(frozen=True)
class BranchFacts:
    # What decides a worktree branch's verdict. `branch` is None for a detached HEAD.
    # `is_base_branch`: it is the trunk or the default branch itself. The merge states are
    # merged (True), not merged (False) or unknown (None), against trunk and against the
    # default branch (the same when trunk is the default branch). `remote_branch_exists`:
    # its upstream is a remote-tracking branch that exists. `newest_commit_at`: the newer of
    # its tip's and its remote branch's committer dates.
    branch: str | None
    is_base_branch: bool
    merged_into_trunk: bool | None
    trunk_merged_by: MergedBy | None
    merged_into_default: bool | None
    default_merged_by: MergedBy | None
    remote_branch_exists: bool
    newest_commit_at: datetime | None


def _has_unpushed(facts: FolderFacts) -> bool | None:
    # A detached HEAD's commits count as unpushed only when no local branch holds them.
    if facts.unpushed is None:
        return None
    if facts.unpushed == 0:
        return False
    if not facts.detached:
        return True
    if facts.detached_commit_on_a_branch is None:
        return None
    return not facts.detached_commit_on_a_branch


def folder_verdict(facts: FolderFacts) -> tuple[FolderVerdict, FolderReason | None]:
    # The first matching row wins: in use, keep (main folder, gone, unknown, uncommitted,
    # unpushed), ask (precious ignored files), safe.
    if facts.in_use:
        return FolderVerdict.IN_USE, None
    if facts.is_main:
        return FolderVerdict.KEEP, FolderReason.MAIN_FOLDER
    if facts.missing:
        return FolderVerdict.KEEP, FolderReason.GONE
    has_unpushed = _has_unpushed(facts)
    if facts.uncommitted is None or has_unpushed is None or facts.precious_ignored is None:
        return FolderVerdict.KEEP, FolderReason.UNKNOWN
    if facts.uncommitted > 0:
        return FolderVerdict.KEEP, FolderReason.UNCOMMITTED
    if has_unpushed:
        return FolderVerdict.KEEP, FolderReason.UNPUSHED
    if facts.precious_ignored:
        return FolderVerdict.ASK, None
    return FolderVerdict.SAFE, None


def with_ignored_files(
    verdict: FolderVerdict, reason: FolderReason | None, precious: list[str] | None
) -> tuple[FolderVerdict, FolderReason | None]:
    # The verdict of a folder judged without its ignored files (Reads.ignored off), once they
    # are read: only a safe one can change, to ask (precious files) or keep: unknown (git could
    # not read them), by the rows of folder_verdict.
    if verdict is not FolderVerdict.SAFE:
        return verdict, reason
    return folder_verdict(
        FolderFacts(
            in_use=False,
            is_main=False,
            missing=False,
            uncommitted=0,
            unpushed=0,
            precious_ignored=precious,
        )
    )


def needs_ignored_files(facts: FolderFacts) -> bool:
    # Ignored files are read only for a folder that would be safe without them: for any other,
    # a row above "ask" decides, so reading them could change nothing.
    verdict, _reason = folder_verdict(replace(facts, precious_ignored=[]))
    return verdict is FolderVerdict.SAFE


def branch_verdict(
    facts: BranchFacts, *, now: datetime, stale_days: int
) -> tuple[BranchVerdict | None, MergedBy | None]:
    # (verdict, done_by): None for a detached HEAD; the trunk's and the default branch's own
    # are always open; done when merged into trunk or the default branch; unknown when git
    # could not tell either; stale when its remote branch exists and its newest commit is
    # older than `stale_days`; else open.
    if facts.branch is None:
        return None, None
    if facts.is_base_branch:
        return BranchVerdict.OPEN, None
    if facts.merged_into_trunk is True:
        return BranchVerdict.DONE, facts.trunk_merged_by
    if facts.merged_into_default is True:
        return BranchVerdict.DONE, facts.default_merged_by
    if facts.merged_into_trunk is None or facts.merged_into_default is None:
        return BranchVerdict.UNKNOWN, None
    if (
        facts.remote_branch_exists
        and facts.newest_commit_at is not None
        and now - facts.newest_commit_at > timedelta(days=stale_days)
    ):
        return BranchVerdict.STALE, None
    return BranchVerdict.OPEN, None


def is_listed(
    worktree: Worktree,
    *,
    orphans_only: bool,
    folders: Collection[FolderVerdict],
    states: Collection[BranchVerdict],
) -> bool:
    """Whether `worktree ls` lists `worktree`: every filter given must match (an empty
    collection matches everything). A detached HEAD has no branch verdict, so it matches no
    state. A gone folder is never a table row (it is on the prune line), so with a folder or
    state filter it is left out of the JSON too; without one the JSON lists it as ever."""
    if orphans_only and not worktree.orphan:
        return False
    if (folders or states) and worktree.missing:
        return False
    if folders and worktree.folder_verdict not in folders:
        return False
    return not states or worktree.branch_verdict in states
