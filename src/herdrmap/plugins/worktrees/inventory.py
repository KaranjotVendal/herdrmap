from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from herdrmap.core.models import Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.fetch import fetch_repositories
from herdrmap.plugins.worktrees.fetch_record import FetchRecord, last_fetched
from herdrmap.plugins.worktrees.models import (
    DefaultBranch,
    FetchOutcome,
    FetchSkip,
    GitWorktree,
    MergedBy,
    Owner,
    Worktree,
)
from herdrmap.plugins.worktrees.prs import merged_pull_request_heads
from herdrmap.plugins.worktrees.sizes import SizeCache
from herdrmap.plugins.worktrees.squash import PatchIdCache, squash_state
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT_FOLDER = ".git"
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


def discover_repositories(
    terminals: list[Terminal],
    roots: list[Path],
    *,
    live_only: bool,
    checkouts: list[Path] | None = None,
) -> list[Path]:
    # The common git folders of the repositories holding the terminals' folders (live
    # terminals only when `live_only`), of the repositories under the roots and of the
    # `checkouts` (folders known to be worktrees), each once.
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
    for common in _in_parallel(git.common_dir, existing):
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
    common: Path, head: str | None, default: DefaultBranch | None
) -> DefaultBranch | None:
    # The default branch as one worktree is compared with it: its usual refs, unless the
    # worktree shares no history with any of them but does with a candidate left out as
    # unrelated (work on the other project); then with those.
    if default is None or not default.unrelated_tips or head is None:
        return default
    if any(git.merge_base(common, head, default.tips[ref]) != "" for ref in default.refs):
        return default
    sharing = [
        ref
        for ref, commit in default.unrelated_tips.items()
        if git.merge_base(common, head, commit) not in {"", None}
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


def _merge_state(
    common: Path,
    entry: GitWorktree,
    default: DefaultBranch | None,
    *,
    check_prs: bool,
    gh_binary: str,
    patch_ids: PatchIdCache,
) -> tuple[int | None, bool | None, MergedBy | None, str | None]:
    # (ahead, merged, merged_by, merged_into): merged by ancestry, else by a squash or rebase
    # (patch-ids), else by a pull request (--check-prs); merged_into is the short name of the
    # ref it matched (None for a pull request). A squash check that could not be read leaves
    # merged unknown unless a pull request says it is merged.
    tip = tip_of(entry)
    if default is None or tip is None:
        return None, None, None, None
    ahead_commits = git.commits_ahead(common, tip, default.refs)
    ahead = len(ahead_commits) if ahead_commits is not None else None
    containing = next((ref for ref in default.refs if git.is_ancestor(common, tip, ref)), None)
    if containing is not None:
        return ahead, True, MergedBy.GIT, git.short_ref(containing)
    squashed: bool | None = None
    squash_kind: MergedBy | None = None
    matched_ref: str | None = None
    if entry.head is not None:
        squashed, squash_kind, matched_ref = squash_state(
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
    fetched: bool | None = None
    fetch_error: str | None = None
    fetch_skipped: FetchSkip | None = None


def _scan(
    common: Path,
    terminals: list[Terminal],
    fetch_outcome: FetchOutcome | None = None,
    fetch_record: FetchRecord | None = None,
) -> RepositoryScan | None:
    entries = git.list_worktrees(common)
    if not entries:
        return None
    remote_names = git.remotes(common) or []
    return RepositoryScan(
        common=common,
        name=entries[0].path.name,
        default=git.default_branch(common, remote_names),
        entries=entries,
        owners=owners_of([entry.path for entry in entries], terminals),
        last_fetched=last_fetched(common, fetch_record),
        has_remote=bool(remote_names),
        fetched=fetch_outcome.fetched if fetch_outcome is not None else None,
        fetch_error=fetch_outcome.error if fetch_outcome is not None else None,
        fetch_skipped=fetch_outcome.skipped if fetch_outcome is not None else None,
    )


def _describe(
    repository: RepositoryScan,
    entry: GitWorktree,
    *,
    check_prs: bool,
    gh_binary: str,
    patch_ids: PatchIdCache,
) -> Worktree:
    uncommitted = None if entry.missing else git.uncommitted_count(entry.path)
    comparison = comparison_for(repository.common, entry.head, repository.default)
    ahead, merged, merged_by, merged_into = _merge_state(
        repository.common,
        entry,
        comparison,
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=patch_ids,
    )
    entry_owners = repository.owners[entry.path]
    on_default_branch = repository.default is not None and entry.branch == repository.default.name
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
    )


def describe_worktrees(
    common_dirs: list[Path],
    terminals: list[Terminal],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
    owned_only: bool = False,
    patch_ids: PatchIdCache | None = None,
) -> list[Worktree]:
    # Every worktree of the repositories, in repository order, read in parallel. With
    # `owned_only`, only worktrees that hold some terminal's folder are read in full.
    return describe_scans(
        scan_repositories(common_dirs, terminals),
        check_prs=check_prs,
        gh_binary=gh_binary,
        owned_only=owned_only,
        patch_ids=patch_ids,
    )


def scan_repositories(
    common_dirs: list[Path],
    terminals: list[Terminal],
    fetch_outcomes: dict[Path, FetchOutcome] | None = None,
    fetch_record: FetchRecord | None = None,
) -> list[RepositoryScan]:
    # Each repository's worktree list, default branch and owners (cheap: no status reads),
    # with how its fetch went when `worktree ls` fetched first.
    outcomes = fetch_outcomes or {}
    return [
        repository
        for repository in _in_parallel(
            lambda common: _scan(common, terminals, outcomes.get(common), fetch_record),
            common_dirs,
        )
        if repository is not None
    ]


def owned_paths(repositories: list[RepositoryScan]) -> frozenset[Path]:
    return frozenset(
        entry.path
        for repository in repositories
        for entry in repository.entries
        if repository.owners[entry.path]
    )


def describe_scans(
    repositories: list[RepositoryScan],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
    owned_only: bool = False,
    patch_ids: PatchIdCache | None = None,
) -> list[Worktree]:
    # Without a patch-id cache, one is kept for this call only.
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    jobs = [
        (repository, entry)
        for repository in repositories
        for entry in repository.entries
        if not owned_only or repository.owners[entry.path]
    ]
    return _in_parallel(
        lambda job: _describe(
            job[0], job[1], check_prs=check_prs, gh_binary=gh_binary, patch_ids=run_patch_ids
        ),
        jobs,
    )


def worktrees_of(
    common: Path,
    terminals: list[Terminal],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
    patch_ids: PatchIdCache | None = None,
) -> list[Worktree]:
    return describe_worktrees(
        [common], terminals, check_prs=check_prs, gh_binary=gh_binary, patch_ids=patch_ids
    )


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
) -> list[Worktree]:
    """Every worktree of the repositories holding live terminals, of those under `roots` and
    of the `checkouts`. With `fetch`, each repository's default branch is fetched first
    (fetch.fetch_repositories, the only write); everything else only reads. Sizes are measured
    only when a size cache is given; the patch-id cache is saved once at the end. Patch-ids
    are cached by commit, so a fetch that moves a remote-tracking ref leaves them valid.
    `announce_fetch` is told how many repositories are about to be fetched (not when none);
    `fetch_record` keeps herdrmap's own fetch times, which count as fetches like FETCH_HEAD."""
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    common_dirs = discover_repositories(terminals, roots, live_only=True, checkouts=checkouts)
    fetch_outcomes = (
        fetch_repositories(common_dirs, fetch_record, announce_fetch)
        if fetch and common_dirs
        else {}
    )
    worktrees = describe_scans(
        scan_repositories(common_dirs, terminals, fetch_outcomes, fetch_record),
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=run_patch_ids,
    )
    run_patch_ids.save()
    if size_cache is None:
        return worktrees
    sizes = size_cache.sizes([worktree.path for worktree in worktrees if not worktree.missing])
    return [
        worktree.model_copy(update={"size_kib": sizes.get(worktree.path)}) for worktree in worktrees
    ]
