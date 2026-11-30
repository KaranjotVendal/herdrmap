from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field

# The version of `herdrmap worktree ls --json`; its own, since its shape did not change when
# herdrmap's map JSON went to version 2. Still 1: compared_to, merged_into, last_fetched,
# has_remote, fetched, fetch_error, fetch_skipped, trunk, trunk_source, trunk_compared_to,
# ahead_of_trunk, the merged_by values "squash", "rebase" and "no_changes", unpushed,
# behind_trunk, last_commit_at, upstream, upstream_gone, precious_ignored, folder_verdict,
# folder_reason, branch_verdict and branch_done_by were added without changing an existing key.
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
    # The repository's default branch (from origin/HEAD, else main, else master) and the refs a
    # worktree is compared with: of its upstream remote's and origin's remote-tracking branches
    # and the local branch, those that exist and that no other one contains. Usually one ref;
    # two or three when they have diverged, and then merged into any of them counts. `tips`
    # holds each ref's commit; `compared_to` is the first ref's short name ("origin/main").
    name: str
    refs: list[str]
    tips: dict[str, str] = Field(default_factory=dict)
    compared_to: str | None = None
    # Candidate refs that share no history with origin's (an upstream remote, or a local branch
    # tracking one, that holds an unrelated project), with their commits: used only for a
    # worktree that shares no history with any of `refs`.
    unrelated_tips: dict[str, str] = Field(default_factory=dict)
    # The remotes whose remote-tracking branch of it is a candidate that shares history with
    # origin's (the upstream remote's and origin's): the ones `worktree ls` fetches.
    tracking_remotes: list[str] = Field(default_factory=list)


class TrunkSource(StrEnum):
    # Where a repository's trunk came from. SETTING: worktree_trunks in the config. TRACKED:
    # the remote-tracking branch most local branches track (under another name than their
    # own). DEFAULT: neither, so the trunk is the default branch.
    SETTING = "setting"
    TRACKED = "tracked"
    DEFAULT = "default"


class Trunk(BaseModel, frozen=True):
    # The branch a repository's work is based on, compared like the default branch (`branch`
    # is the default branch itself when the trunk is it). `shown_as` names it in the text
    # line: the tracked remote-tracking branch ("origin/release-2") or the configured name.
    branch: DefaultBranch
    source: TrunkSource
    shown_as: str


class FetchSkip(StrEnum):
    # Why `worktree ls` did not fetch a repository it could have fetched. RECENT: its
    # non-empty FETCH_HEAD is newer than fetch.FETCH_FRESH_SECONDS.
    RECENT = "recent"


class FetchOutcome(BaseModel, frozen=True):
    # One repository's fetch by `worktree ls`: whether it succeeded (None when it was skipped,
    # with `skipped` saying why) and why not (a short reason). `remote_heads` holds what
    # ls-remote listed after the fetch ({remote: {branch: commit}}), for this run only.
    fetched: bool | None
    error: str | None = None
    skipped: FetchSkip | None = None
    remote_heads: dict[str, dict[str, str]] = Field(default_factory=dict)
    # Why a remote's branches could not be listed ("could not list branches on origin:
    # network"); the fetch itself is judged apart from it.
    listing_error: str | None = None


class MergedBy(StrEnum):
    # GIT: the branch tip is an ancestor of the default branch. SQUASH: the branch's whole
    # change since the merge base has the same patch-id as one commit on the default branch
    # since then (a squash merge). REBASE: each of the branch's own commits has the patch-id of
    # a commit on the default branch (a rebase merge). NO_CHANGES: the tip is not on the default branch but changes
    # nothing since the merge base. PULL_REQUEST: a merged pull request has the branch as its
    # head (asked only with --check-prs). Git itself sees only GIT as merged (`git branch -d`).
    GIT = "git"
    SQUASH = "squash"
    REBASE = "rebase"
    NO_CHANGES = "no_changes"
    PULL_REQUEST = "pull_request"


class FolderVerdict(StrEnum):
    # Whether a worktree's folder can go without losing anything. IN_USE: a live session's
    # folder is inside it. KEEP: something would be lost or cannot be read (FolderReason says
    # which). ASK: otherwise clean, but precious ignored files are there. SAFE: none of these.
    SAFE = "safe"
    ASK = "ask"
    KEEP = "keep"
    IN_USE = "in_use"


class FolderReason(StrEnum):
    # Why a folder is kept. MAIN_FOLDER: the repository's main worktree. GONE: the folder is
    # missing. UNKNOWN: git could not read its status, unpushed commits or ignored files.
    # UNCOMMITTED: changed or untracked files. UNPUSHED: commits on no remote-tracking branch
    # and not on trunk.
    MAIN_FOLDER = "main_folder"
    GONE = "gone"
    UNKNOWN = "unknown"
    UNCOMMITTED = "uncommitted"
    UNPUSHED = "unpushed"


class BranchVerdict(StrEnum):
    # Whether a worktree's branch is finished. DONE: merged into trunk (or the default branch)
    # by any route merged_by names. STALE: not done, its remote branch exists and its newest
    # commit is older than the stale limit. UNKNOWN: git could not tell (never done, never
    # stale). OPEN: everything else, and always the trunk's and the default branch's own.
    DONE = "done"
    OPEN = "open"
    STALE = "stale"
    UNKNOWN = "unknown"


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
    # The short name of the ref the worktree was compared with ("origin/main", "main").
    compared_to: str | None = None
    ahead: int | None
    merged: bool | None
    merged_by: MergedBy | None
    # The short name of the ref it is merged into ("origin/main"); None when not merged, or
    # merged by a pull request.
    merged_into: str | None = None
    owner: Owner | None
    owners: list[Owner] = Field(default_factory=list)
    # Its branch is the repository's default branch: never an orphan, its branch never deleted.
    on_default_branch: bool = False
    orphan: bool
    size_kib: int | None = None
    # The repository's last fetch time (None when it was never fetched) and whether it has any
    # remote to fetch from.
    last_fetched: datetime | None = None
    has_remote: bool = False
    # Whether `worktree ls` fetched the repository this run: None when it did not try (fetching
    # turned off, no remote, no remote-tracking default branch), with `fetch_error` saying why
    # a fetch failed.
    fetched: bool | None = None
    fetch_error: str | None = None
    # Set (with `fetched` None) when it could have been fetched but was not: "recent".
    fetch_skipped: FetchSkip | None = None
    # The repository's trunk (a branch name, like default_branch), where it came from, the
    # short name of the ref compared with and how many commits are on none of its refs; the
    # same as default_branch, compared_to and ahead when the trunk is the default branch.
    trunk: str | None = None
    trunk_source: TrunkSource | None = None
    trunk_compared_to: str | None = None
    ahead_of_trunk: int | None = None
    # How many commits reachable from HEAD are on no remote-tracking branch and not on trunk,
    # and how many trunk commits HEAD lacks; None when unknown.
    unpushed: int | None = None
    behind_trunk: int | None = None
    # HEAD's committer date, in UTC.
    last_commit_at: datetime | None = None
    # The branch's configured upstream ("origin/feature-x") and whether git marks it gone
    # (None without an upstream, or when unknown).
    upstream: str | None = None
    upstream_gone: bool | None = None
    # Ignored paths (relative to the worktree, a fully ignored folder once, as "data/") that
    # are not rebuildable. Read only for a folder that is otherwise safe; None for any other,
    # and when git could not read them.
    precious_ignored: list[str] | None = None
    folder_verdict: FolderVerdict = FolderVerdict.KEEP
    folder_reason: FolderReason | None = None
    # None for a detached HEAD; branch_done_by says how a DONE branch was merged.
    branch_verdict: BranchVerdict | None = None
    branch_done_by: MergedBy | None = None
    # How the text line names the trunk ("origin/release-2"). Text only, never in the JSON.
    trunk_shown_as: str | None = Field(default=None, exclude=True)
    # Whether `last_fetched` is herdrmap's own recorded fetch (not FETCH_HEAD): the freshness
    # line then names the ref it refreshed. Text only, never in the JSON.
    last_fetch_recorded: bool = Field(default=False, exclude=True)
    # Why ls-remote could not list a remote's branches this run, so gone upstreams there may
    # show as present. Text only, never in the JSON.
    listing_error: str | None = Field(default=None, exclude=True)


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
    folder_verdict: FolderVerdict
    branch_verdict: BranchVerdict | None
    trunk: str | None
    last_commit_at: datetime | None


class RemovalRefusal(StrEnum):
    # Why `herdrmap worktree rm` will not go ahead. MAIN_WORKTREE, LIVE_SESSION and MISSING hold
    # even with --force; UNSAFE (the folder verdict is keep: uncommitted, unpushed or unknown)
    # is lifted by --force.
    MAIN_WORKTREE = "main_worktree"
    LIVE_SESSION = "live_session"
    UNSAFE = "unsafe"
    # Its folder is already gone; `git worktree prune` in the repository tidies git's record.
    MISSING = "missing"


class PreciousFile(BaseModel, frozen=True):
    # A precious ignored path of a worktree (relative to it, a folder with a trailing "/") and
    # its disk use in KiB; None when it could not be measured in time.
    path: str
    size_kib: int | None


class StaleRemoteBranch(BaseModel, frozen=True):
    # A stale branch's own remote branch, as `worktree rm` shows it before asking to delete
    # it: the remote, the branch's name there, the commit herdrmap read for it (the push's
    # lease) and the whole days since the branch's newest commit.
    remote: str
    branch: str
    commit: str
    idle_days: int

    @property
    def shown_as(self) -> str:
        return f"{self.remote}/{self.branch}"


class RemovalPlan(BaseModel, frozen=True):
    # Exactly what removing a worktree would lose, and whether it may go ahead. The file and
    # commit lists are None when git could not read them. `unpushed_commits` are those on no
    # remote-tracking branch and not on trunk (none for a done branch); `precious_files` and
    # `rebuildable_ignored` are its ignored paths, which `git worktree remove` deletes too
    # (both empty for a folder rm refuses whatever happens, None when git could not read
    # them). `worktree.folder_verdict` is judged with all of these. `branch_kept_because`
    # says why the branch stays when `delete_branch` is False. `branch_commit` is the commit
    # the local branch was at when checked: it is deleted only while still there.
    # `stale_remote` is set for a stale branch rm may offer to delete on its remote.
    worktree: Worktree
    uncommitted_files: list[str] | None
    unmerged_commits: list[str] | None
    unpushed_commits: list[str] | None = Field(default_factory=list)
    precious_files: list[PreciousFile] | None = Field(default_factory=list)
    rebuildable_ignored: list[str] | None = Field(default_factory=list)
    delete_branch: bool
    branch_kept_because: str | None = None
    branch_commit: str | None = None
    stale_remote: StaleRemoteBranch | None = None
    live_owners: list[Owner]
    refusal: RemovalRefusal | None


class RemovalOutcome(BaseModel, frozen=True):
    removed: bool
    message: str
    branch_deleted: bool
    branch_message: str | None


class StaleBranchOutcome(BaseModel, frozen=True):
    # What deleting a stale branch on its remote and here did, with a line for each.
    remote_deleted: bool
    branch_deleted: bool
    messages: list[str]
