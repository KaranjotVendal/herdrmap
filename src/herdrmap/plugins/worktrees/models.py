from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

# The version of `herdrmap worktree ls --json`; its own, since its shape did not change when
# herdrmap's map JSON went to version 2.
WORKTREE_JSON_VERSION = 1


class GitWorktree(BaseModel, frozen=True):
    # One entry of `git worktree list --porcelain`. The first entry of a repository is its main
    # worktree. `branch` is None for a detached HEAD; `missing` means its folder is gone.
    path: Path
    head: str | None
    branch: str | None
    is_main: bool
    missing: bool


class DefaultBranch(BaseModel, frozen=True):
    # The repository's default branch (from origin/HEAD, else main, else master) and the refs
    # that hold it: the local branch and its remote-tracking branch, whichever exist.
    name: str
    refs: list[str]


class MergedBy(StrEnum):
    # GIT: the branch tip is an ancestor of the default branch. PULL_REQUEST: a merged pull
    # request has the branch as its head (asked only with --check-prs; counts squash merges).
    GIT = "git"
    PULL_REQUEST = "pull_request"


class Owner(BaseModel, frozen=True):
    # A terminal whose folder is inside the worktree (the deepest worktree that holds it).
    address: str
    name: str | None
    live: bool


class Worktree(BaseModel, frozen=True):
    # What `herdrmap worktree ls` reports for one worktree. Counts are None when they could not
    # be read (a missing folder, no default branch). `owner` is the first live owner, else the
    # first gone one, else None. `size_kib` is filled only with --size.
    repo: str
    common_dir: Path
    path: Path
    branch: str | None
    head: str | None
    is_main: bool
    missing: bool
    uncommitted: int | None
    default_branch: str | None
    ahead: int | None
    merged: bool | None
    merged_by: MergedBy | None
    owner: Owner | None
    owners: list[Owner] = Field(default_factory=list)
    # Its branch is the repository's default branch: never an orphan, its branch never deleted.
    on_default_branch: bool = False
    orphan: bool
    size_kib: int | None = None


class WorktreeListing(BaseModel, frozen=True):
    version: int = WORKTREE_JSON_VERSION
    worktrees: list[Worktree] = Field(default_factory=list)


class SessionWorktree(BaseModel, frozen=True):
    # A session's extras under "worktree": the worktree its folder is in.
    path: str
    repo: str
    branch: str | None
    is_main: bool
    uncommitted: int | None
    ahead: int | None
    merged: bool | None


class RemovalRefusal(StrEnum):
    # Why `herdrmap worktree rm` will not go ahead. MAIN_WORKTREE, LIVE_SESSION and MISSING hold
    # even with --force; UNSAFE (uncommitted files or unmerged commits, or either unknown) is
    # lifted by --force.
    MAIN_WORKTREE = "main_worktree"
    LIVE_SESSION = "live_session"
    UNSAFE = "unsafe"
    # Its folder is already gone; `git worktree prune` in the repository tidies git's record.
    MISSING = "missing"


class RemovalPlan(BaseModel, frozen=True):
    # Exactly what removing a worktree would lose, and whether it may go ahead. The file and
    # commit lists are None when git could not read them. `branch_kept_because` says why the
    # branch stays when `delete_branch` is False.
    worktree: Worktree
    uncommitted_files: list[str] | None
    unmerged_commits: list[str] | None
    delete_branch: bool
    branch_kept_because: str | None = None
    live_owners: list[Owner]
    refusal: RemovalRefusal | None


class RemovalOutcome(BaseModel, frozen=True):
    removed: bool
    message: str
    branch_deleted: bool
    branch_message: str | None
