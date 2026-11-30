from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from herdrmap.core.models import Terminal, TerminalState
from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.commit_facts import CommitFactCache
from herdrmap.plugins.worktrees.fetch import fetch_repositories
from herdrmap.plugins.worktrees.fetch_record import (
    FetchRecord,
    last_fetch_is_recorded,
    last_fetched,
)
from herdrmap.plugins.worktrees.models import (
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


def _trunk_state(
    repository: RepositoryScan,
    entry: GitWorktree,
    default_comparison: DefaultBranch | None,
    ahead: int | None,
    facts: CommitFactCache,
) -> tuple[str | None, int | None]:
    # (trunk_compared_to, ahead_of_trunk): compared the way the default branch is. When the
    # trunk is the default branch, its values are copied (no git call).
    trunk = repository.trunk
    if trunk is None:
        return None, None
    if trunk.branch is repository.default:
        return (default_comparison.compared_to if default_comparison is not None else None), ahead
    comparison = comparison_for(repository.common, entry.head, trunk.branch, facts)
    compared_to = comparison.compared_to if comparison is not None else None
    tip = tip_of(entry)
    if comparison is None or tip is None:
        return compared_to, None
    return compared_to, _ahead_of(
        repository.common, tip, _tip_commit(repository, entry), comparison, facts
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
    # Every local branch's and remote-tracking ref's commit, read once with the default branch.
    refs: git.RepositoryRefs | None = None
    # The branch the repository's work is based on (worktree_trunks, else the one most
    # branches track, else the default branch); None without either.
    trunk: Trunk | None = None


def _scan(
    common: Path,
    terminals: list[Terminal],
    fetch_outcome: FetchOutcome | None,
    fetch_record: FetchRecord | None,
    listings: WorktreeListings,
    history: git.History | None,
    configured_trunk: str | None,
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
        refs=refs,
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


def _describe(
    repository: RepositoryScan,
    entry: GitWorktree,
    *,
    check_prs: bool,
    gh_binary: str,
    patch_ids: PatchIdCache,
    facts: CommitFactCache,
) -> Worktree:
    # The working-tree status is read live every time; only commit facts come from the cache.
    uncommitted = None if entry.missing else git.uncommitted_count(entry.path)
    comparison = comparison_for(repository.common, entry.head, repository.default, facts)
    ahead, merged, merged_by, merged_into = _merge_state(
        repository,
        entry,
        comparison,
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=patch_ids,
        facts=facts,
    )
    trunk_compared_to, ahead_of_trunk = _trunk_state(repository, entry, comparison, ahead, facts)
    trunk = repository.trunk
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
        last_fetch_recorded=repository.last_fetch_recorded,
        trunk=trunk.branch.name if trunk is not None else None,
        trunk_source=trunk.source if trunk is not None else None,
        trunk_compared_to=trunk_compared_to,
        ahead_of_trunk=ahead_of_trunk,
        trunk_shown_as=trunk.shown_as if trunk is not None else None,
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


def scan_repositories(
    common_dirs: list[Path],
    terminals: list[Terminal],
    fetch_outcomes: dict[Path, FetchOutcome] | None = None,
    fetch_record: FetchRecord | None = None,
    *,
    listings: WorktreeListings | None = None,
    history: git.History | None = None,
    trunks_by_common: Mapping[Path, str] | None = None,
) -> list[RepositoryScan]:
    # Each repository's worktree list, default branch, trunk (`trunks_by_common` holds the
    # configured ones, by common dir) and owners (cheap: no status reads), with how its fetch
    # went when `worktree ls` fetched first. A few git calls per repository, none per
    # worktree; repositories are read in parallel.
    outcomes = fetch_outcomes or {}
    run_listings = listings or WorktreeListings()
    configured = trunks_by_common or {}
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
    # The ahead counts of the repository's branch worktrees against the one ref of `default`
    # (the default branch, or the trunk), in a single git call, kept in `facts` for _describe.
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
        and facts.known_ahead(repository.common, tip, [base]) is None
    }
    if len(branch_tips) < 2:
        return
    counts = git.ahead_counts(repository.common, list(branch_tips), base)
    for branch, (tip, count) in (counts or {}).items():
        if branch_tips.get(branch) == tip:
            facts.record_ahead(repository.common, tip, [base], count)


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
) -> list[Worktree]:
    # Without a patch-id or commit fact cache, one is kept for this call only. With `only`,
    # just the worktree at that path is read in full (its owners still come from all of its
    # repository's worktrees).
    run_patch_ids = patch_ids if patch_ids is not None else PatchIdCache()
    run_facts = commit_facts if commit_facts is not None else CommitFactCache()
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
    return _in_parallel(
        lambda job: _describe(
            job[0],
            job[1],
            check_prs=check_prs,
            gh_binary=gh_binary,
            patch_ids=run_patch_ids,
            facts=run_facts,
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
    only: Path | None = None,
    trunks: Mapping[Path, str] | None = None,
) -> list[Worktree]:
    # Read live: no commit fact cache from earlier runs. `trunks` is the worktree_trunks
    # setting (by main worktree path).
    listings = WorktreeListings()
    return describe_scans(
        scan_repositories(
            [common],
            terminals,
            listings=listings,
            trunks_by_common=configured_trunks([common], trunks, listings),
        ),
        check_prs=check_prs,
        gh_binary=gh_binary,
        patch_ids=patch_ids,
        only=only,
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
    commit_facts: CommitFactCache | None = None,
    trunks: Mapping[Path, str] | None = None,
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
    saved at the end like the patch-ids; working-tree status is always read live."""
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
    # are read again.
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
    )
    run_patch_ids.save()
    run_facts.save()
    if size_cache is None:
        return worktrees
    sizes = size_cache.sizes([worktree.path for worktree in worktrees if not worktree.missing])
    return [
        worktree.model_copy(update={"size_kib": sizes.get(worktree.path)}) for worktree in worktrees
    ]
