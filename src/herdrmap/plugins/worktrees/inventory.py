from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from herdrmap.core.models import WORKTREE_STALE_DAYS_DEFAULT, Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.commit_facts import CommitFactCache
from herdrmap.plugins.worktrees.fetch import fetch_repositories
from herdrmap.plugins.worktrees.fetch_record import (
    FetchRecord,
    last_fetch_is_recorded,
    last_fetched,
)
from herdrmap.plugins.worktrees.ignored import precious_paths
from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    DefaultBranch,
    FetchOutcome,
    FetchSkip,
    GitWorktree,
    MergedBy,
    Owner,
    Trunk,
    Worktree,
)
from herdrmap.plugins.worktrees.prs import merged_pull_request_heads
from herdrmap.plugins.worktrees.sizes import SizeCache
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.plugins.worktrees.verdicts import (
    BranchFacts,
    FolderFacts,
    branch_verdict,
    folder_verdict,
    needs_ignored_files,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT_FOLDER = ".git"
_REMOTES_PREFIX = "refs/remotes/"
_LOCAL_BRANCH_PREFIX = "refs/heads/"
_ORIGIN = "origin"
# git calls run in parallel threads; each is its own process.
_GIT_WORKERS = 8
# How deep under <app folder>/<repo> a worktree folder may sit: a branch name with slashes
# ("feature/checkout") nests it one folder deeper per slash.
_APP_FOLDER_MAX_BRANCH_DEPTH = 4


def _in_parallel[Item, Result](
    work: Callable[[Item], Result], items: Iterable[Item]
) -> list[Result]:
    item_list = list(items)
    if len(item_list) <= 1:
        return [work(item) for item in item_list]
    with ThreadPoolExecutor(max_workers=min(_GIT_WORKERS, len(item_list))) as executor:
        return list(executor.map(work, item_list))


class WorktreeListings:
    # Each repository's `git worktree list`, read once however often a run asks for it
    # (discovery confirms a folder against it, the scan then lists the same worktrees).
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listings: dict[Path, list[GitWorktree]] = {}

    def of(self, common: Path) -> list[GitWorktree]:
        with self._lock:
            if common in self._listings:
                return self._listings[common]
        listing = git.list_worktrees(common)
        with self._lock:
            return self._listings.setdefault(common, listing)


def is_inside(folder: Path, worktree_path: Path) -> bool:
    return folder == worktree_path or worktree_path in folder.parents


def local_folder(terminal: Terminal) -> Path | None:
    # The terminal's folder when it is on this machine, with symlinks resolved.
    return terminal.cwd.resolve() if terminal.machine is None else None


def _repositories_under(root: Path) -> list[Path]:
    # The root itself when it is a repository, and each folder directly under it that is.
    root = root.expanduser()
    candidates = [root]
    try:
        candidates.extend(sorted(child for child in root.iterdir() if child.is_dir()))
    except OSError:
        logger.warning(f"worktree root {root} could not be read")
    return [candidate for candidate in candidates if (candidate / _GIT_FOLDER).exists()]


def _child_folders(folder: Path) -> list[Path]:
    try:
        return sorted(child for child in folder.iterdir() if child.is_dir())
    except OSError:
        return []


def app_worktree_checkouts(app_folder: Path) -> list[Path]:
    # The worktree folders in the terminal app's folder (<folder>/<repo>/<branch>, a branch
    # with slashes nesting deeper): each folder holding a .git, not looked into further. A
    # missing folder has none.
    checkouts: list[Path] = []
    for repository_folder in _child_folders(app_folder.expanduser()):
        pending = [(child, 1) for child in _child_folders(repository_folder)]
        while pending:
            folder, depth = pending.pop(0)
            if (folder / _GIT_FOLDER).exists():
                checkouts.append(folder)
            elif depth < _APP_FOLDER_MAX_BRANCH_DEPTH:
                pending.extend((child, depth + 1) for child in _child_folders(folder))
    return checkouts


def _common_dirs(folders: list[Path], listings: WorktreeListings) -> list[Path | None]:
    # Each folder's common git folder (None outside a repository), as `git rev-parse
    # --git-common-dir` gives it. Read from the files on disk where they settle it and the
    # repository's worktree list names the checkout (no git call per folder); git is asked for
    # every other folder.
    found = [git.discover_on_disk(folder) for folder in folders]
    candidates = list(dict.fromkeys(item.common for item in found if item.common is not None))
    listed = dict(zip(candidates, _in_parallel(listings.of, candidates), strict=True))

    def confirmed(item: git.DiskDiscovery) -> bool:
        return item.common is not None and any(
            entry.path == item.top_level and not entry.missing for entry in listed[item.common]
        )

    asked_folders = list(
        dict.fromkeys(
            folder
            for folder, item in zip(folders, found, strict=True)
            if not item.checked or (item.common is not None and not confirmed(item))
        )
    )
    asked = dict(zip(asked_folders, _in_parallel(git.common_dir, asked_folders), strict=True))
    return [asked.get(folder, item.common) for folder, item in zip(folders, found, strict=True)]


def discover_repositories(
    terminals: list[Terminal],
    roots: list[Path],
    *,
    live_only: bool,
    checkouts: list[Path] | None = None,
    listings: WorktreeListings | None = None,
) -> list[Path]:
    # The common git folders of the repositories holding the terminals' folders (live
    # terminals only when `live_only`), of the repositories under the roots and of the
    # `checkouts` (folders known to be worktrees), each once. The worktree lists read on the
    # way are kept in `listings` for the scan.
    folders: list[Path] = []
    for terminal in terminals:
        if live_only and terminal.state is not TerminalState.LIVE:
            continue
        folder = local_folder(terminal)
        if folder is not None and folder not in folders:
            folders.append(folder)
    for root in roots:
        folders.extend(_repositories_under(root))
    folders.extend(checkouts or [])
    existing = [folder for folder in folders if folder.is_dir()]
    common_dirs: list[Path] = []
    for common in _common_dirs(existing, listings or WorktreeListings()):
        if common is not None and common not in common_dirs:
            common_dirs.append(common)
    return common_dirs


def owners_of(worktree_paths: list[Path], terminals: list[Terminal]) -> dict[Path, list[Owner]]:
    # Each terminal belongs to the deepest worktree that holds its folder (the longest path
    # wins); a finished terminal is a gone owner.
    owners: dict[Path, list[Owner]] = {path: [] for path in worktree_paths}
    for terminal in terminals:
        folder = local_folder(terminal)
        if folder is None:
            continue
        holders = [path for path in worktree_paths if is_inside(folder, path)]
        if not holders:
            continue
        deepest = max(holders, key=lambda path: len(path.parts))
        owners[deepest].append(
            Owner(
                address=terminal.address,
                name=terminal.name,
                live=terminal.state is TerminalState.LIVE,
            )
        )
    return owners


def primary_owner(owners: list[Owner]) -> Owner | None:
    return next((owner for owner in owners if owner.live), owners[0] if owners else None)


def is_orphan(
    *,
    is_main: bool,
    owners: list[Owner],
    merged: bool | None,
    uncommitted: int | None,
    ahead: int | None = 0,
    on_default_branch: bool = False,
) -> bool:
    # Safe to tidy: not the main worktree, not on the default branch, no live owner, merged,
    # nothing uncommitted. Anything git could not read (None) is not safe.
    return (
        not is_main
        and not on_default_branch
        and not any(owner.live for owner in owners)
        and merged is True
        and uncommitted == 0
        and ahead is not None
    )


def tip_of(entry: GitWorktree) -> str | None:
    # The branch's full ref (never a bare name, which a same-named tag would shadow), else the
    # detached commit.
    return git.branch_ref(entry.branch) if entry.branch is not None else entry.head


def comparison_for(
    common: Path,
    head: str | None,
    default: DefaultBranch | None,
    history: git.History | None = None,
) -> DefaultBranch | None:
    # The default branch as one worktree is compared with it: its usual refs, unless the
    # worktree shares no history with any of them but does with a candidate left out as
    # unrelated (work on the other project); then with those.
    if default is None or not default.unrelated_tips or head is None:
        return default
    reader = history if history is not None else git.LIVE_HISTORY
    if any(reader.merge_base(common, head, default.tips[ref]) != "" for ref in default.refs):
        return default
    sharing = [
        ref
        for ref, commit in default.unrelated_tips.items()
        if reader.merge_base(common, head, commit) not in {"", None}
    ]
    if not sharing:
        return default
    return default.model_copy(
        update={
            "refs": sharing,
            "tips": {ref: default.unrelated_tips[ref] for ref in sharing},
            "compared_to": git.short_ref(sharing[0]),
            "unrelated_tips": {},
        }
    )


def _merged_by_pull_request(common: Path, entry: GitWorktree, gh_binary: str) -> bool:
    # A merged pull request counts only when its head commit is this worktree's tip or comes
    # after it, so a branch name re-used for new work stays unmerged.
    if entry.branch is None or entry.head is None:
        return False
    heads = merged_pull_request_heads(entry.branch, entry.path, gh_binary)
    return any(
        head == entry.head or git.is_ancestor(common, entry.head, head) for head in heads or []
    )


def _by_commit(tip_commit: str | None, default: DefaultBranch) -> list[str] | None:
    # The commits of the default branch's refs, when they and the tip's commit are all known
    # (then facts are read by commit, through the cache); else None.
    base_commits = [default.tips.get(ref) for ref in default.refs]
    if tip_commit is None or any(commit is None for commit in base_commits):
        return None
    return [commit for commit in base_commits if commit is not None]


def _ahead_of(
    common: Path,
    tip: str,
    tip_commit: str | None,
    default: DefaultBranch,
    facts: CommitFactCache,
) -> int | None:
    # How many of the tip's commits are on none of the default branch's (or trunk's) refs.
    bases = _by_commit(tip_commit, default)
    if tip_commit is not None and bases is not None:
        return facts.ahead(common, tip_commit, bases)
    ahead_commits = git.commits_ahead(common, tip, default.refs)
    return len(ahead_commits) if ahead_commits is not None else None


def _ahead_and_containing(
    common: Path,
    tip: str,
    tip_commit: str | None,
    default: DefaultBranch,
    facts: CommitFactCache,
) -> tuple[int | None, str | None]:
    # How many of the tip's commits are on none of the default branch's refs, and the first
    # ref holding the tip. By commit (through the cache) when the tip's and the refs' commits
    # are known, else by name. With commits ahead no ref can hold the tip; with none ahead of
    # a single ref, that ref holds it.
    ahead = _ahead_of(common, tip, tip_commit, default, facts)
    if tip_commit is not None and _by_commit(tip_commit, default) is not None:

        def holds(ref: str) -> bool:
            return facts.is_ancestor(common, tip_commit, default.tips[ref])
    else:

        def holds(ref: str) -> bool:
            return git.is_ancestor(common, tip, ref)

    if ahead is not None and ahead > 0:
        return ahead, None
    if ahead == 0 and len(default.refs) == 1:
        return ahead, default.refs[0]
    return ahead, next((ref for ref in default.refs if holds(ref)), None)


def _merge_state(
    repository: RepositoryScan,
    entry: GitWorktree,
    default: DefaultBranch | None,
    *,
    check_prs: bool,
    gh_binary: str,
    patch_ids: PatchIdCache,
    facts: CommitFactCache,
) -> tuple[int | None, bool | None, MergedBy | None, str | None]:
    # (ahead, merged, merged_by, merged_into): merged by ancestry, else by a squash or rebase
    # (patch-ids), else by a pull request (--check-prs); merged_into is the short name of the
    # ref it matched (None for a pull request). A squash check that could not be read leaves
    # merged unknown unless a pull request says it is merged.
    common = repository.common
    tip = tip_of(entry)
    if default is None or tip is None:
        return None, None, None, None
    tip_commit = _tip_commit(repository, entry)
    ahead, containing = _ahead_and_containing(common, tip, tip_commit, default, facts)
    if containing is not None:
        return ahead, True, MergedBy.GIT, git.short_ref(containing)
    squashed: bool | None = None
    squash_kind: MergedBy | None = None
    matched_ref: str | None = None
    if entry.head is not None:
        squashed, squash_kind, matched_ref = facts.squash_state(
            common, entry.head, {ref: default.tips[ref] for ref in default.refs}, patch_ids
        )
    if squashed:
        return ahead, True, squash_kind, git.short_ref(matched_ref) if matched_ref else None
    if (
        check_prs
        and not entry.is_main
        and not entry.missing
        and _merged_by_pull_request(common, entry, gh_binary)
    ):
        return ahead, True, MergedBy.PULL_REQUEST, None
    return ahead, squashed, None, None


def _tip_commit(repository: RepositoryScan, entry: GitWorktree) -> str | None:
    # The branch's commit from the refs read once, else the detached commit.
    if entry.branch is None:
        return entry.head
    return repository.refs.branch_tip(entry.branch) if repository.refs is not None else None


def _behind(
    common: Path,
    tip: str,
    tip_commit: str | None,
    base: DefaultBranch,
    facts: CommitFactCache,
) -> int | None:
    # How many commits of the base's refs the tip lacks.
    bases = _by_commit(tip_commit, base)
    if tip_commit is not None and bases is not None:
        return facts.behind(common, tip_commit, bases)
    return git.commits_behind(common, tip, base.refs)


@dataclass(frozen=True)
class Reads:
    # Which reads a caller needs beyond the default-branch facts. `behind`: behind_trunk.
    # `verdicts`: what only the verdicts use (unpushed commits, whether a local branch holds a
    # detached HEAD's commit, ignored files and the merge state against a trunk that is not the
    # default branch). `unpushed_in_use`: unpushed commits also for a worktree in use (whose
    # folder is in use whatever they are). `ignored`: ignored files, for a folder that would be
    # safe without them (with `verdicts`); without it the folder verdict is judged as if there
    # were none and the caller reads them itself.
    behind: bool = True
    verdicts: bool = True
    unpushed_in_use: bool = True
    ignored: bool = True


# worktree ls reads everything; map, show and page only what their extras need; worktree rm
# reads the ignored files itself, for any folder it may remove (removal.plan_removal).
LIST_READS = Reads()
MAP_READS = Reads(behind=False, unpushed_in_use=False)
REMOVAL_READS = Reads(behind=False, unpushed_in_use=False, ignored=False)


@dataclass(frozen=True)
class TrunkState:
    # One worktree against its repository's trunk: the short name of the ref compared with,
    # the commits ahead and behind, and whether (and how) it is merged into it.
    compared_to: str | None = None
    ahead: int | None = None
    behind: int | None = None
    merged: bool | None = None
    merged_by: MergedBy | None = None


def _trunk_state(
    repository: RepositoryScan,
    entry: GitWorktree,
    default_comparison: DefaultBranch | None,
    default_state: tuple[int | None, bool | None, MergedBy | None, str | None],
    *,
    patch_ids: PatchIdCache,
    facts: CommitFactCache,
    reads: Reads,
) -> TrunkState:
    # Compared the way the default branch is. When the trunk is the default branch, its
    # values are copied (only the behind count is read, with `reads.behind`). Its merge state
    # is read only with `reads.verdicts` and when the worktree is not merged into the default
    # branch (merged there already counts as done); none of its commits ahead means merged by
    # ancestry, so no patch-ids are compared; it never asks for pull requests (the default
    # branch's check already did).
    trunk = repository.trunk
    tip = tip_of(entry)
    if trunk is None:
        return TrunkState()
    tip_commit = _tip_commit(repository, entry)
    ahead, merged, merged_by, _merged_into = default_state
    if trunk.branch is repository.default:
        default_compared_to = (
            default_comparison.compared_to if default_comparison is not None else None
        )
        if default_comparison is None or tip is None:
            return TrunkState(compared_to=default_compared_to, merged=merged, merged_by=merged_by)
        return TrunkState(
            compared_to=default_compared_to,
            ahead=ahead,
            behind=_behind(repository.common, tip, tip_commit, default_comparison, facts)
            if reads.behind
            else None,
            merged=merged,
            merged_by=merged_by,
        )
    comparison = comparison_for(repository.common, entry.head, trunk.branch, facts)
    compared_to = comparison.compared_to if comparison is not None else None
    if comparison is None or tip is None:
        return TrunkState(compared_to=compared_to)
    trunk_ahead = _ahead_of(repository.common, tip, tip_commit, comparison, facts)
    behind = (
        _behind(repository.common, tip, tip_commit, comparison, facts) if reads.behind else None
    )
    if merged is True or not reads.verdicts:
        return TrunkState(compared_to=compared_to, ahead=trunk_ahead, behind=behind)
    if trunk_ahead == 0:
        return TrunkState(
            compared_to=compared_to,
            ahead=trunk_ahead,
            behind=behind,
            merged=True,
            merged_by=MergedBy.GIT,
        )
    _ahead, trunk_merged, trunk_merged_by, _into = _merge_state(
        repository,
        entry,
        comparison,
        check_prs=False,
        gh_binary="",
        patch_ids=patch_ids,
        facts=facts,
    )
    return TrunkState(
        compared_to=compared_to,
        ahead=trunk_ahead,
        behind=behind,
        merged=trunk_merged,
        merged_by=trunk_merged_by,
    )


@dataclass(frozen=True)
class RepositoryScan:
    # One repository's worktrees and, for each, the terminals inside it.
    common: Path
    name: str
    default: DefaultBranch | None
    entries: list[GitWorktree]
    owners: dict[Path, list[Owner]]
    last_fetched: datetime | None
    has_remote: bool
    last_fetch_recorded: bool = False
    fetched: bool | None = None
    fetch_error: str | None = None
    fetch_skipped: FetchSkip | None = None
    listing_error: str | None = None
    # Every local branch's and remote-tracking ref's commit, read once with the default branch.
    refs: git.RepositoryRefs | None = None
    # The branch the repository's work is based on (worktree_trunks, else the one most
    # branches track, else the default branch); None without either.
    trunk: Trunk | None = None
    remote_names: list[str] = field(default_factory=list)
    # The branches on each remote ls-remote listed this run ({remote: {branch: commit}}):
    # only after a fetch (`ls --fetch`, rm's refresh); empty otherwise.
    remote_heads: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


def _scan(
    common: Path,
    terminals: list[Terminal],
    fetch_outcome: FetchOutcome | None,
    fetch_record: FetchRecord | None,
    listings: WorktreeListings,
    history: git.History | None,
    configured_trunk: str | None,
    remote_heads: Mapping[str, Mapping[str, str]],
) -> RepositoryScan | None:
    entries = listings.of(common)
    if not entries:
        return None
    remote_names = git.remotes(common) or []
    refs = git.repository_refs(common)
    default = git.default_branch(common, remote_names, refs=refs, history=history)
    return RepositoryScan(
        common=common,
        name=entries[0].path.name,
        default=default,
        entries=entries,
        owners=owners_of([entry.path for entry in entries], terminals),
        last_fetched=last_fetched(common, fetch_record),
        has_remote=bool(remote_names),
        last_fetch_recorded=last_fetch_is_recorded(common, fetch_record),
        fetched=fetch_outcome.fetched if fetch_outcome is not None else None,
        fetch_error=fetch_outcome.error if fetch_outcome is not None else None,
        fetch_skipped=fetch_outcome.skipped if fetch_outcome is not None else None,
        listing_error=fetch_outcome.listing_error if fetch_outcome is not None else None,
        refs=refs,
        remote_names=remote_names,
        remote_heads=remote_heads,
        trunk=git.trunk(
            common,
            default,
            refs,
            remote_names,
            configured_trunk,
            history=history,
            place=entries[0].path,
        ),
    )


@dataclass(frozen=True)
class VerdictSettings:
    # What the verdicts are judged by: the time now, worktree_stale_days and
    # worktree_rebuildable.
    now: datetime
    stale_days: int = WORKTREE_STALE_DAYS_DEFAULT
    rebuildable: tuple[str, ...] = ()


def _unpushed_excluded(repository: RepositoryScan) -> list[str] | None:
    # The commits whose history is not unpushed: every remote-tracking branch's and the
    # trunk's refs', sorted; None when the refs are unknown.
    if repository.refs is None:
        return None
    trunk_tips = list(repository.trunk.branch.tips.values()) if repository.trunk else []
    return sorted({*repository.refs.remote_tracking_tips(), *trunk_tips})


def _head_commit(repository: RepositoryScan, entry: GitWorktree) -> str | None:
    return _tip_commit(repository, entry) or entry.head


def _utc(seconds: int | None) -> datetime | None:
    return datetime.fromtimestamp(seconds, tz=UTC) if seconds is not None else None


def _unpushed(
    repository: RepositoryScan, entry: GitWorktree, facts: CommitFactCache
) -> tuple[int | None, bool | None]:
    # (unpushed commits, for a detached HEAD with some: whether a local branch holds its
    # commit).
    head = _head_commit(repository, entry)
    excluded = _unpushed_excluded(repository)
    if head is None or excluded is None:
        return None, None
    unpushed = facts.unpushed(repository.common, head, excluded)
    if entry.branch is not None or not unpushed:
        return unpushed, None
    return unpushed, git.on_a_local_branch(repository.common, head)


@dataclass(frozen=True)
class RemoteBranch:
    # A branch's own remote branch: its remote-tracking ref, the remote, the branch's name
    # there, its commit (the one ls-remote listed when it ran, else the remote-tracking ref's)
    # and the remote-tracking commit's committer date in seconds (None when git gave none).
    # `moved`: ls-remote listed another commit than the remote-tracking ref holds, so its
    # date says nothing about the remote branch (never stale, never offered for deletion).
    ref: str
    remote: str
    name: str
    commit: str
    committed_at: int | None
    moved: bool = False


@dataclass(frozen=True)
class UpstreamState:
    # A branch's configured upstream ("origin/feature-x") and whether it is gone (None
    # without one, or when the refs are unknown); and its own remote branch, when one exists.
    name: str | None = None
    gone: bool | None = None
    own_remote: RemoteBranch | None = None


def _on_remote(repository: RepositoryScan, remote: str, branch: str) -> bool:
    # Whether ls-remote saw `branch` on `remote` this run; True when the remote was not
    # listed (then its remote-tracking ref is all herdrmap knows).
    heads = repository.remote_heads.get(remote)
    return heads is None or branch in heads


def _remote_branch(
    repository: RepositoryScan, ref: str, remote: str, name: str
) -> RemoteBranch | None:
    # The remote branch behind the remote-tracking `ref`, when the ref exists and ls-remote (if
    # it ran) still saw the branch on its remote.
    refs = repository.refs
    if refs is None or ref not in refs.tips or not _on_remote(repository, remote, name):
        return None
    listed = repository.remote_heads.get(remote, {}).get(name)
    return RemoteBranch(
        ref=ref,
        remote=remote,
        name=name,
        commit=listed or refs.tips[ref],
        committed_at=refs.committed_at.get(ref),
        moved=listed is not None and listed != refs.tips[ref],
    )


def _own_remote(repository: RepositoryScan, branch: str) -> RemoteBranch | None:
    # The branch's own remote branch: its upstream when that is a remote-tracking branch that
    # exists and is not the trunk or the default branch (a branch made with
    # `git worktree add -b feature-x <path> origin/main` tracks origin/main, which is its base,
    # not its own); else a remote-tracking branch of the same name (origin's first). A branch
    # ls-remote did not see on its remote this run does not count, even when its
    # remote-tracking ref is still here (nothing is pruned).
    refs = repository.refs
    if refs is None:
        return None
    upstream = refs.upstreams.get(git.branch_ref(branch))
    if upstream is not None and upstream.ref.startswith(_REMOTES_PREFIX):
        upstream_branch = upstream.merge_ref.removeprefix(_LOCAL_BRANCH_PREFIX)
        base_names = {
            base.name
            for base in (
                repository.default,
                repository.trunk.branch if repository.trunk is not None else None,
            )
            if base is not None
        }
        if upstream_branch == branch or upstream_branch not in base_names:
            found = _remote_branch(repository, upstream.ref, upstream.remote, upstream_branch)
            if found is not None:
                return found
    remotes = sorted(repository.remote_names, key=lambda remote: remote != _ORIGIN)
    return next(
        (
            found
            for remote in remotes
            if (
                found := _remote_branch(
                    repository, f"{_REMOTES_PREFIX}{remote}/{branch}", remote, branch
                )
            )
            is not None
        ),
        None,
    )


def _upstream_gone(repository: RepositoryScan, upstream: git.Upstream) -> bool:
    # Gone when ls-remote listed the upstream's remote this run and the branch was not there;
    # otherwise git's own [gone] marker (its remote-tracking ref is missing).
    refs = repository.refs
    heads = repository.remote_heads.get(upstream.remote)
    if heads is not None and upstream.merge_ref.startswith(_LOCAL_BRANCH_PREFIX):
        return upstream.merge_ref.removeprefix(_LOCAL_BRANCH_PREFIX) not in heads
    return refs is None or upstream.ref not in refs.tips


def _upstream_state(repository: RepositoryScan, branch: str | None) -> UpstreamState:
    refs = repository.refs
    if refs is None or branch is None:
        return UpstreamState()
    own = _own_remote(repository, branch)
    upstream = refs.upstreams.get(git.branch_ref(branch))
    if upstream is None:
        return UpstreamState(own_remote=own)
    return UpstreamState(
        name=git.short_ref(upstream.ref),
        gone=_upstream_gone(repository, upstream),
        own_remote=own,
    )


def _describe(
    repository: RepositoryScan,
    entry: GitWorktree,
    *,
    check_prs: bool,
    gh_binary: str,
    patch_ids: PatchIdCache,
    facts: CommitFactCache,
    verdict_settings: VerdictSettings,
    commit_times: Mapping[str, int],
    reads: Reads,
) -> Worktree:
    # The working-tree status is read live every time; only commit facts come from the cache.
    # What `reads` leaves out stays None. Ignored files are read live too, but only for a
    # folder that is otherwise safe (verdicts.needs_ignored_files); `precious_ignored` is None
    # for the others. A done branch's commits are on trunk (or the default branch) in some
    # form, so its folder counts nothing as unpushed.
    uncommitted = None if entry.missing else git.uncommitted_count(entry.path)
    comparison = comparison_for(repository.common, entry.head, repository.default, facts)
    default_state = _merge_state(
        repository,
        entry,
        comparison,
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=patch_ids,
        facts=facts,
    )
    ahead, merged, merged_by, merged_into = default_state
    trunk_state = _trunk_state(
        repository,
        entry,
        comparison,
        default_state,
        patch_ids=patch_ids,
        facts=facts,
        reads=reads,
    )
    trunk = repository.trunk
    entry_owners = repository.owners[entry.path]
    in_use = any(owner.live for owner in entry_owners)
    on_default_branch = repository.default is not None and entry.branch == repository.default.name
    head = _head_commit(repository, entry)
    head_time = commit_times.get(head) if head is not None else None
    upstream = _upstream_state(repository, entry.branch)
    own_remote = upstream.own_remote
    own_remote_time = own_remote.committed_at if own_remote is not None else None
    times = [time for time in (head_time, own_remote_time) if time is not None]
    branch_state, branch_done_by = branch_verdict(
        BranchFacts(
            branch=entry.branch,
            is_base_branch=on_default_branch
            or (trunk is not None and entry.branch == trunk.branch.name),
            merged_into_trunk=trunk_state.merged,
            trunk_merged_by=trunk_state.merged_by,
            merged_into_default=merged if repository.default is not None else False,
            default_merged_by=merged_by,
            # A remote branch that moved since it was fetched may hold new commits: never
            # stale on the dates herdrmap has.
            remote_branch_exists=own_remote_time is not None
            and own_remote is not None
            and not own_remote.moved,
            newest_commit_at=_utc(max(times)) if times else None,
        ),
        now=verdict_settings.now,
        stale_days=verdict_settings.stale_days,
    )
    reads_unpushed = reads.verdicts and (reads.unpushed_in_use or not in_use)
    unpushed, detached_on_a_branch = (
        _unpushed(repository, entry, facts) if reads_unpushed else (None, None)
    )
    folder_facts = FolderFacts(
        in_use=in_use,
        is_main=entry.is_main,
        missing=entry.missing,
        uncommitted=uncommitted,
        unpushed=0 if branch_state is BranchVerdict.DONE else unpushed,
        precious_ignored=[],
        detached=entry.branch is None,
        detached_commit_on_a_branch=detached_on_a_branch,
    )
    precious: list[str] | None = None
    if reads.verdicts and reads.ignored and needs_ignored_files(folder_facts):
        ignored = git.ignored_paths(entry.path)
        precious = (
            precious_paths(ignored, verdict_settings.rebuildable) if ignored is not None else None
        )
        folder_facts = replace(folder_facts, precious_ignored=precious)
    folder, folder_reason = folder_verdict(folder_facts)
    return Worktree(
        repo=repository.name,
        common_dir=repository.common,
        path=entry.path,
        branch=entry.branch,
        head=entry.head,
        is_main=entry.is_main,
        missing=entry.missing,
        uncommitted=uncommitted,
        default_branch=repository.default.name if repository.default is not None else None,
        compared_to=comparison.compared_to if comparison is not None else None,
        ahead=ahead,
        merged=merged,
        merged_by=merged_by,
        merged_into=merged_into,
        owner=primary_owner(entry_owners),
        owners=entry_owners,
        on_default_branch=on_default_branch,
        orphan=is_orphan(
            is_main=entry.is_main,
            owners=entry_owners,
            merged=merged,
            uncommitted=uncommitted,
            ahead=ahead,
            on_default_branch=on_default_branch,
        ),
        last_fetched=repository.last_fetched,
        has_remote=repository.has_remote,
        fetched=repository.fetched,
        fetch_error=repository.fetch_error,
        fetch_skipped=repository.fetch_skipped,
        listing_error=repository.listing_error,
        last_fetch_recorded=repository.last_fetch_recorded,
        trunk=trunk.branch.name if trunk is not None else None,
        trunk_source=trunk.source if trunk is not None else None,
        trunk_compared_to=trunk_state.compared_to,
        ahead_of_trunk=trunk_state.ahead,
        trunk_shown_as=trunk.shown_as if trunk is not None else None,
        unpushed=unpushed,
        behind_trunk=trunk_state.behind,
        last_commit_at=_utc(head_time),
        upstream=upstream.name,
        upstream_gone=upstream.gone,
        precious_ignored=precious,
        folder_verdict=folder,
        folder_reason=folder_reason,
        branch_verdict=branch_state,
        branch_done_by=branch_done_by,
    )


def configured_trunks(
    common_dirs: list[Path], trunks: Mapping[Path, str] | None, listings: WorktreeListings
) -> dict[Path, str]:
    # The worktree_trunks setting (by main worktree path, resolved) by common dir, for the
    # repositories it names. No git call without a setting.
    if not trunks:
        return {}
    found: dict[Path, str] = {}
    for common in common_dirs:
        entries = listings.of(common)
        if entries and entries[0].is_main and entries[0].path in trunks:
            found[common] = trunks[entries[0].path]
    return found


def _heads_of(
    common: Path,
    listed_heads: Mapping[Path, Mapping[str, Mapping[str, str]]],
    outcomes: Mapping[Path, FetchOutcome],
) -> Mapping[str, Mapping[str, str]]:
    # What ls-remote listed for the repository this run: given directly (rm's refresh), else
    # from its fetch outcome (`ls --fetch`); nothing without either.
    if common in listed_heads:
        return listed_heads[common]
    outcome = outcomes.get(common)
    return outcome.remote_heads if outcome is not None else {}


def scan_repositories(
    common_dirs: list[Path],
    terminals: list[Terminal],
    fetch_outcomes: dict[Path, FetchOutcome] | None = None,
    fetch_record: FetchRecord | None = None,
    *,
    listings: WorktreeListings | None = None,
    history: git.History | None = None,
    trunks_by_common: Mapping[Path, str] | None = None,
    remote_heads: Mapping[Path, Mapping[str, Mapping[str, str]]] | None = None,
) -> list[RepositoryScan]:
    # Each repository's worktree list, default branch, trunk (`trunks_by_common` holds the
    # configured ones, by common dir) and owners (cheap: no status reads), with how its fetch
    # went when `worktree ls` fetched first and what ls-remote listed then (`remote_heads`,
    # by common dir; also from rm's refresh). A few git calls per repository, none per
    # worktree; repositories are read in parallel.
    outcomes = fetch_outcomes or {}
    run_listings = listings or WorktreeListings()
    configured = trunks_by_common or {}
    listed_heads = remote_heads or {}
    return [
        repository
        for repository in _in_parallel(
            lambda common: _scan(
                common,
                terminals,
                outcomes.get(common),
                fetch_record,
                run_listings,
                history,
                configured.get(common),
                _heads_of(common, listed_heads, outcomes),
            ),
            common_dirs,
        )
        if repository is not None
    ]


def owned_paths(
    common_dirs: list[Path], terminals: list[Terminal], listings: WorktreeListings
) -> frozenset[Path]:
    # The worktrees holding some terminal's folder, from the worktree lists alone.
    paths: set[Path] = set()
    for common in common_dirs:
        entry_paths = [entry.path for entry in listings.of(common)]
        owners = owners_of(entry_paths, terminals)
        paths.update(path for path in entry_paths if owners[path])
    return frozenset(paths)


def _count_ahead_together(
    repository: RepositoryScan,
    entries: list[GitWorktree],
    facts: CommitFactCache,
    default: DefaultBranch | None,
) -> None:
    # The ahead and behind counts of the repository's branch worktrees against the one ref of
    # `default` (the default branch, or the trunk), in a single git call, kept in `facts` for
    # _describe; a branch is counted when either is not kept yet.
    # Skipped when the comparison can differ per worktree (unrelated candidates, diverged
    # refs), when `facts` keeps nothing for the repository (shallow, grafts, replace refs) or
    # nothing is missing; when git cannot do it, each worktree counts its own.
    if (
        default is None
        or repository.refs is None
        or len(default.refs) != 1
        or default.unrelated_tips
        or default.refs[0] not in default.tips
        or not facts.keeps(repository.common)
    ):
        return
    base = default.tips[default.refs[0]]
    branch_tips = {
        entry.branch: tip
        for entry in entries
        if entry.branch is not None
        and (tip := repository.refs.branch_tip(entry.branch)) is not None
        and (
            facts.known_ahead(repository.common, tip, [base]) is None
            or facts.known_behind(repository.common, tip, [base]) is None
        )
    }
    if len(branch_tips) < 2:
        return
    counts = git.ahead_counts(repository.common, list(branch_tips), base)
    for branch, (tip, ahead, behind) in (counts or {}).items():
        if branch_tips.get(branch) == tip:
            facts.record_ahead(repository.common, tip, [base], ahead)
            facts.record_behind(repository.common, tip, [base], behind)


def _count_unpushed_together(
    repository: RepositoryScan, entries: list[GitWorktree], facts: CommitFactCache
) -> None:
    # The unpushed counts of the repository's worktrees, in a single git call, kept in
    # `facts` for _describe. Skipped when `facts` keeps nothing for the repository or fewer
    # than two are missing (each worktree then counts its own).
    excluded = _unpushed_excluded(repository)
    if excluded is None or not facts.keeps(repository.common):
        return
    heads = list(
        dict.fromkeys(
            head
            for entry in entries
            if (head := _head_commit(repository, entry)) is not None
            and facts.known_unpushed(repository.common, head, excluded) is None
        )
    )
    if len(heads) < 2:
        return
    for head, count in (git.unpushed_counts(repository.common, heads, excluded) or {}).items():
        facts.record_unpushed(repository.common, head, excluded, count)


def _commit_times(repository: RepositoryScan, entries: list[GitWorktree]) -> dict[str, int]:
    # Each worktree HEAD's committer date: from the refs read once, and for a detached HEAD no
    # ref points at, from one git call for all of them.
    refs = repository.refs
    by_commit = (
        {
            commit: refs.committed_at[ref]
            for ref, commit in refs.tips.items()
            if ref in refs.committed_at
        }
        if refs is not None
        else {}
    )
    heads = {head for entry in entries if (head := _head_commit(repository, entry)) is not None}
    times = {head: by_commit[head] for head in heads if head in by_commit}
    unknown = sorted(heads - set(times))
    found = git.commit_times(repository.common, unknown)
    if found is None:
        # One commit git cannot read fails the whole read: ask for each on its own.
        found = {}
        for commit in unknown:
            found.update(git.commit_times(repository.common, [commit]) or {})
    times.update(found)
    return times


def _compared_branches(repository: RepositoryScan) -> list[DefaultBranch | None]:
    # The default branch, and the trunk when it is another branch.
    trunk = repository.trunk
    if trunk is None or trunk.branch is repository.default:
        return [repository.default]
    return [repository.default, trunk.branch]


def describe_scans(
    repositories: list[RepositoryScan],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
    owned_only: bool = False,
    patch_ids: PatchIdCache | None = None,
    commit_facts: CommitFactCache | None = None,
    only: Path | None = None,
    verdict_settings: VerdictSettings | None = None,
    reads: Reads | None = None,
) -> list[Worktree]:
    # Without a patch-id or commit fact cache, one is kept for this call only. With `only`,
    # just the worktree at that path is read in full (its owners still come from all of its
    # repository's worktrees). `reads` defaults to MAP_READS with `owned_only` (map, show,
    # page), else LIST_READS. Verdicts are judged at the time now with the default settings
    # unless `verdict_settings` says otherwise.
    run_reads = reads or (MAP_READS if owned_only else LIST_READS)
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    run_facts = commit_facts if commit_facts is not None else CommitFactCache()
    run_verdict_settings = verdict_settings or VerdictSettings(now=datetime.now(tz=UTC))
    jobs = [
        (repository, entry)
        for repository in repositories
        for entry in repository.entries
        if (not owned_only or repository.owners[entry.path])
        and (only is None or entry.path == only)
    ]
    comparisons = [
        (repository, comparison)
        for repository in repositories
        for comparison in _compared_branches(repository)
    ]
    _in_parallel(
        lambda pair: _count_ahead_together(
            pair[0],
            [entry for job_repository, entry in jobs if job_repository is pair[0]],
            run_facts,
            pair[1],
        ),
        comparisons,
    )

    def entries_of(repository: RepositoryScan, *, unpushed_only: bool = False) -> list[GitWorktree]:
        return [
            entry
            for job_repository, entry in jobs
            if job_repository is repository
            and not (
                unpushed_only
                and (
                    not run_reads.verdicts
                    or (
                        not run_reads.unpushed_in_use
                        and any(owner.live for owner in repository.owners[entry.path])
                    )
                )
            )
        ]

    _in_parallel(
        lambda repository: _count_unpushed_together(
            repository, entries_of(repository, unpushed_only=True), run_facts
        ),
        repositories,
    )
    times = dict(
        zip(
            [repository.common for repository in repositories],
            _in_parallel(
                lambda repository: _commit_times(repository, entries_of(repository)),
                repositories,
            ),
            strict=True,
        )
    )
    return _in_parallel(
        lambda job: _describe(
            job[0],
            job[1],
            check_prs=check_prs,
            gh_binary=gh_binary,
            patch_ids=run_patch_ids,
            facts=run_facts,
            verdict_settings=run_verdict_settings,
            commit_times=times[job[0].common],
            reads=run_reads,
        ),
        jobs,
    )


@dataclass(frozen=True)
class RemovalRead:
    # One worktree as `worktree rm` reads it (REMOVAL_READS) and the commits its folder would
    # lose: "<short hash> <subject>" lines on no remote-tracking branch and not on trunk (none
    # when its branch is done); None when git could not tell. `branch_commit` is the commit
    # its local branch is at, and `own_remote` the branch's own remote branch (as in the
    # branch verdict); None without them.
    worktree: Worktree
    unpushed_commits: list[str] | None
    branch_commit: str | None = None
    own_remote: RemoteBranch | None = None


def _unpushed_commits(
    repository: RepositoryScan, entry: GitWorktree, worktree: Worktree
) -> list[str] | None:
    # The commits behind worktree.unpushed, listed; a done branch's, and a detached HEAD's
    # that a local branch holds, count as none, as in the folder verdict.
    if worktree.branch_verdict is BranchVerdict.DONE or worktree.unpushed == 0:
        return []
    head = _head_commit(repository, entry)
    excluded = _unpushed_excluded(repository)
    if worktree.unpushed is None or head is None or excluded is None:
        return None
    if entry.branch is None:
        on_a_branch = git.on_a_local_branch(repository.common, head)
        if on_a_branch is None:
            return None
        if on_a_branch:
            return []
    return git.commits_outside(repository.common, head, excluded)


def read_for_removal(
    common: Path,
    folder: Path,
    terminals: list[Terminal],
    *,
    patch_ids: PatchIdCache,
    trunks: Mapping[Path, str] | None = None,
    verdict_settings: VerdictSettings | None = None,
    remote_heads: Mapping[str, Mapping[str, str]] | None = None,
) -> RemovalRead | None:
    # The worktree at `folder` in the repository `common`, read live: no commit fact cache,
    # so nothing an earlier run kept can change what `worktree rm` decides. `trunks` is the
    # worktree_trunks setting (by main worktree path); `remote_heads` what rm's refresh
    # listed with ls-remote ({remote: {branch: commit}}). None when the repository does not
    # list `folder`.
    listings = WorktreeListings()
    repositories = scan_repositories(
        [common],
        terminals,
        listings=listings,
        trunks_by_common=configured_trunks([common], trunks, listings),
        remote_heads={common: remote_heads} if remote_heads else None,
    )
    worktrees = describe_scans(
        repositories,
        patch_ids=patch_ids,
        only=folder,
        verdict_settings=verdict_settings,
        reads=REMOVAL_READS,
    )
    for repository in repositories:
        for entry in repository.entries:
            if entry.path != folder:
                continue
            worktree = next(found for found in worktrees if found.path == folder)
            refs = repository.refs
            return RemovalRead(
                worktree=worktree,
                unpushed_commits=None
                if worktree.missing
                else _unpushed_commits(repository, entry, worktree),
                branch_commit=refs.branch_tip(entry.branch)
                if refs is not None and entry.branch is not None
                else None,
                own_remote=_upstream_state(repository, entry.branch).own_remote,
            )
    return None


def inventory(
    terminals: list[Terminal],
    roots: list[Path],
    *,
    check_prs: bool = False,
    size_cache: SizeCache | None = None,
    gh_binary: str = "gh",
    checkouts: list[Path] | None = None,
    patch_ids: PatchIdCache | None = None,
    fetch: bool = False,
    announce_fetch: Callable[[int], None] | None = None,
    fetch_record: FetchRecord | None = None,
    commit_facts: CommitFactCache | None = None,
    trunks: Mapping[Path, str] | None = None,
    verdict_settings: VerdictSettings | None = None,
) -> list[Worktree]:
    """Every worktree of the repositories holding live terminals, of those under `roots` and
    of the `checkouts`. With `fetch`, each repository's default branch (and its trunk, when
    that differs) is fetched first (fetch.fetch_repositories, the only write); everything
    else only reads. `trunks` is the worktree_trunks setting (by main worktree path). Sizes
    are measured only when a size cache is given; the patch-id cache is saved once at the end. Patch-ids
    are cached by commit, so a fetch that moves a remote-tracking ref leaves them valid.
    `announce_fetch` is told how many repositories are about to be fetched (not when none);
    `fetch_record` keeps herdrmap's own fetch times, which count as fetches like FETCH_HEAD.
    `commit_facts` (merge bases, ancestry, ahead counts, squash verdicts, all by commit) is
    saved at the end like the patch-ids; working-tree status is always read live.
    `verdict_settings` (the time now, worktree_stale_days, worktree_rebuildable) judge the
    folder and branch verdicts."""
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    run_facts = commit_facts if commit_facts is not None else CommitFactCache()
    listings = WorktreeListings()
    common_dirs = discover_repositories(
        terminals, roots, live_only=True, checkouts=checkouts, listings=listings
    )
    trunks_by_common = configured_trunks(common_dirs, trunks, listings)
    fetch_outcomes = (
        fetch_repositories(common_dirs, fetch_record, announce_fetch, trunks_by_common)
        if fetch and common_dirs
        else {}
    )
    # A fetch can move the refs and the worktrees' own state, so after one the worktree lists
    # are read again. What ls-remote listed after the fetch reaches the scans through the
    # outcomes.
    worktrees = describe_scans(
        scan_repositories(
            common_dirs,
            terminals,
            fetch_outcomes,
            fetch_record,
            listings=listings if not fetch_outcomes else None,
            history=run_facts,
            trunks_by_common=trunks_by_common,
        ),
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=run_patch_ids,
        commit_facts=run_facts,
        verdict_settings=verdict_settings,
    )
    run_patch_ids.save()
    run_facts.save()
    if size_cache is None:
        return worktrees
    sizes = size_cache.sizes([worktree.path for worktree in worktrees if not worktree.missing])
    return [
        worktree.model_copy(update={"size_kib": sizes.get(worktree.path)}) for worktree in worktrees
    ]
