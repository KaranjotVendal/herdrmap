from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from herdrmap.core.models import Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.models import (
    DefaultBranch,
    GitWorktree,
    MergedBy,
    Owner,
    Worktree,
)
from herdrmap.plugins.worktrees.prs import merged_pull_request_heads
from herdrmap.plugins.worktrees.sizes import SizeCache
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT_FOLDER = ".git"
# git calls run in parallel threads; each is its own process.
_GIT_WORKERS = 8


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


def discover_repositories(
    terminals: list[Terminal], roots: list[Path], *, live_only: bool
) -> list[Path]:
    # The common git folders of the repositories holding the terminals' folders (live
    # terminals only when `live_only`) and of the repositories under the roots, each once.
    folders: list[Path] = []
    for terminal in terminals:
        if live_only and terminal.state is not TerminalState.LIVE:
            continue
        folder = local_folder(terminal)
        if folder is not None and folder not in folders:
            folders.append(folder)
    for root in roots:
        folders.extend(_repositories_under(root))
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
) -> tuple[int | None, bool | None, MergedBy | None]:
    tip = tip_of(entry)
    if default is None or tip is None:
        return None, None, None
    ahead_commits = git.commits_ahead(common, tip, default.refs)
    ahead = len(ahead_commits) if ahead_commits is not None else None
    if any(git.is_ancestor(common, tip, ref) for ref in default.refs):
        return ahead, True, MergedBy.GIT
    if (
        check_prs
        and not entry.is_main
        and not entry.missing
        and _merged_by_pull_request(common, entry, gh_binary)
    ):
        return ahead, True, MergedBy.PULL_REQUEST
    return ahead, False, None


@dataclass(frozen=True)
class RepositoryScan:
    # One repository's worktrees and, for each, the terminals inside it.
    common: Path
    name: str
    default: DefaultBranch | None
    entries: list[GitWorktree]
    owners: dict[Path, list[Owner]]


def _scan(common: Path, terminals: list[Terminal]) -> RepositoryScan | None:
    entries = git.list_worktrees(common)
    if not entries:
        return None
    return RepositoryScan(
        common=common,
        name=entries[0].path.name,
        default=git.default_branch(common),
        entries=entries,
        owners=owners_of([entry.path for entry in entries], terminals),
    )


def _describe(
    repository: RepositoryScan, entry: GitWorktree, *, check_prs: bool, gh_binary: str
) -> Worktree:
    uncommitted = None if entry.missing else git.uncommitted_count(entry.path)
    ahead, merged, merged_by = _merge_state(
        repository.common, entry, repository.default, check_prs=check_prs, gh_binary=gh_binary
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
        ahead=ahead,
        merged=merged,
        merged_by=merged_by,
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
    )


def describe_worktrees(
    common_dirs: list[Path],
    terminals: list[Terminal],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
    owned_only: bool = False,
) -> list[Worktree]:
    # Every worktree of the repositories, in repository order, read in parallel. With
    # `owned_only`, only worktrees that hold some terminal's folder are read in full.
    return describe_scans(
        scan_repositories(common_dirs, terminals),
        check_prs=check_prs,
        gh_binary=gh_binary,
        owned_only=owned_only,
    )


def scan_repositories(common_dirs: list[Path], terminals: list[Terminal]) -> list[RepositoryScan]:
    # Each repository's worktree list, default branch and owners (cheap: no status reads).
    return [
        repository
        for repository in _in_parallel(lambda common: _scan(common, terminals), common_dirs)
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
) -> list[Worktree]:
    jobs = [
        (repository, entry)
        for repository in repositories
        for entry in repository.entries
        if not owned_only or repository.owners[entry.path]
    ]
    return _in_parallel(
        lambda job: _describe(job[0], job[1], check_prs=check_prs, gh_binary=gh_binary), jobs
    )


def worktrees_of(
    common: Path,
    terminals: list[Terminal],
    *,
    check_prs: bool = False,
    gh_binary: str = "gh",
) -> list[Worktree]:
    return describe_worktrees([common], terminals, check_prs=check_prs, gh_binary=gh_binary)


def inventory(
    terminals: list[Terminal],
    roots: list[Path],
    *,
    check_prs: bool = False,
    size_cache: SizeCache | None = None,
    gh_binary: str = "gh",
) -> list[Worktree]:
    """Every worktree of the repositories holding live terminals and of those under `roots`
    (read only). Sizes are measured only when a size cache is given."""
    worktrees = describe_worktrees(
        discover_repositories(terminals, roots, live_only=True),
        terminals,
        check_prs=check_prs,
        gh_binary=gh_binary,
    )
    if size_cache is None:
        return worktrees
    sizes = size_cache.sizes([worktree.path for worktree in worktrees if not worktree.missing])
    return [
        worktree.model_copy(update={"size_kib": sizes.get(worktree.path)}) for worktree in worktrees
    ]
