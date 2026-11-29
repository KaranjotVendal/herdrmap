from __future__ import annotations

import shlex
from datetime import datetime
from pathlib import Path

from herdrmap.plugins.worktrees.models import MergedBy, RemovalPlan, Worktree
from herdrmap.utils.config import TEXT_COLUMN_MAX_CELLS
from herdrmap.utils.text import aligned_rows, fit_cells, terminal_safe

_MISSING = "-"
_UNKNOWN = "?"
_HEADINGS = ["REPO", "BRANCH", "OWNER", "DIRTY", "AHEAD", "MERGED", "SIZE", "PATH"]
# The columns cut to TEXT_COLUMN_MAX_CELLS: repo, branch and owner (PATH, the last, is whole).
_CUT_COLUMNS = frozenset({0, 1, 2})
_SHOWN_FILES = 20
_SHOWN_COMMITS = 50
# A repository with a remote that was last fetched longer ago than this (or never) gets a
# hint under the table: merged and ahead are only as fresh as the last fetch.
STALE_FETCH_DAYS = 7
_SECONDS_PER_DAY = 86400
_MERGED_TEXT = {
    MergedBy.GIT: "yes",
    MergedBy.SQUASH: "squashed",
    MergedBy.REBASE: "rebased",
    MergedBy.NO_CHANGES: "yes (empty)",
    MergedBy.PULL_REQUEST: "yes (PR)",
}
_MERGED_SUMMARY = {
    MergedBy.GIT: "merged",
    MergedBy.SQUASH: "merged (squashed)",
    MergedBy.REBASE: "merged (rebased)",
    MergedBy.NO_CHANGES: "merged (no changes of its own)",
    MergedBy.PULL_REQUEST: "merged (pull request)",
}


def _count(value: int | None) -> str:
    # A count git could not read is unknown, never zero.
    return _UNKNOWN if value is None else str(value)


def _merged(worktree: Worktree) -> str:
    if worktree.merged is None:
        return _UNKNOWN
    if not worktree.merged:
        return "no"
    return _MERGED_TEXT.get(worktree.merged_by, "yes") if worktree.merged_by else "yes"


def _owner(worktree: Worktree) -> str:
    if worktree.owner is None:
        return _MISSING
    return f"{worktree.owner.address} {'live' if worktree.owner.live else 'gone'}"


def _size(worktree: Worktree) -> str:
    if worktree.size_kib is None:
        return _MISSING
    if worktree.size_kib >= 1024 * 1024:
        return f"{worktree.size_kib / (1024 * 1024):.1f}G"
    return f"{worktree.size_kib / 1024:.1f}M"


def branch_text(worktree: Worktree) -> str:
    if worktree.branch is not None:
        return worktree.branch
    return f"(detached {worktree.head[:8]})" if worktree.head else "(detached)"


def _row(worktree: Worktree) -> list[str]:
    path = str(worktree.path)
    if worktree.is_main:
        path += "  (main)"
    elif worktree.missing:
        path += "  (missing)"
    elif worktree.orphan:
        path += "  (orphan)"
    return [
        worktree.repo,
        branch_text(worktree),
        _owner(worktree),
        _MISSING if worktree.missing else _count(worktree.uncommitted),
        _MISSING if worktree.missing else _count(worktree.ahead),
        _merged(worktree),
        _size(worktree),
        path,
    ]


def _table_cells(row: list[str]) -> list[str]:
    # Every cell terminal_safe, and the repo, branch and owner cut to TEXT_COLUMN_MAX_CELLS.
    return [
        fit_cells(cell, TEXT_COLUMN_MAX_CELLS) if column in _CUT_COLUMNS else terminal_safe(cell)
        for column, cell in enumerate(row)
    ]


def worktree_table(worktrees: list[Worktree]) -> str:
    if not worktrees:
        return "no worktrees found"
    rows = [_HEADINGS, *(_table_cells(_row(worktree)) for worktree in worktrees)]
    return "\n".join(aligned_rows(rows))


def _limited(lines: list[str], limit: int) -> list[str]:
    shown = [f"  {line}" for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"  ... and {len(lines) - limit} more")
    return shown


def _files_lines(files: list[str] | None) -> list[str]:
    if files is None:
        return ["Uncommitted files: unknown (git could not read them)"]
    return [f"Uncommitted files: {len(files)}", *_limited(files, _SHOWN_FILES)]


def _base(worktree: Worktree) -> str:
    return worktree.compared_to or worktree.default_branch or "the default branch"


def _merged_line(worktree: Worktree) -> str:
    if worktree.merged is None:
        state = "unknown (git could not tell)"
    elif not worktree.merged:
        state = "not merged"
    else:
        state = (
            _MERGED_SUMMARY.get(worktree.merged_by, "merged") if worktree.merged_by else "merged"
        )
    target = worktree.merged_into if worktree.merged and worktree.merged_into else _base(worktree)
    return f"Merged:     {state} into {target}"


def _commit_lines(plan: RemovalPlan) -> list[str]:
    base = _base(plan.worktree)
    if plan.unmerged_commits is None:
        return [f"Commits not on {base}: unknown (git could not read them)"]
    return [
        f"Commits not on {base}: {len(plan.unmerged_commits)}",
        *_limited(plan.unmerged_commits, _SHOWN_COMMITS),
    ]


def _branch_line(plan: RemovalPlan) -> str:
    branch = plan.worktree.branch
    if branch is None:
        return "No branch to delete (detached HEAD)."
    if plan.delete_branch:
        return f"Branch {branch} will also be deleted (git branch -d; it is merged)."
    return f"Branch {branch} will be kept ({plan.branch_kept_because})."


def removal_summary(plan: RemovalPlan) -> str:
    # Exactly what removing the worktree would lose.
    worktree = plan.worktree
    lines = [
        f"Worktree:   {worktree.path}",
        f"Repository: {worktree.repo}",
        f"Branch:     {branch_text(worktree)}",
    ]
    if worktree.missing:
        lines.append("Its folder is already gone from disk.")
    else:
        lines.append(_merged_line(worktree))
        lines.extend(_files_lines(plan.uncommitted_files))
        lines.extend(_commit_lines(plan))
    lines.append(_branch_line(plan))
    return "\n".join(terminal_safe(line) for line in lines)


def _fetch_failure(repository: Worktree) -> str | None:
    if repository.fetched is not False:
        return None
    return (
        f"{repository.repo}: fetch failed ({repository.fetch_error}); showing what git already knew"
    )


def _fetch_hint(repository: Worktree, path: Path, now: datetime) -> str | None:
    # Not after a fetch this run succeeded.
    if not repository.has_remote or repository.fetched is True:
        return None
    command = f"run: git -C {shlex.quote(str(path))} fetch"
    if repository.last_fetched is None:
        return f"{repository.repo}: never fetched; {command}"
    days = int((now - repository.last_fetched).total_seconds() // _SECONDS_PER_DAY)
    if days < STALE_FETCH_DAYS:
        return None
    return f"{repository.repo}: last fetched {days} days ago; {command}"


def _prune_hint(repository: Worktree, missing: int, path: Path) -> str | None:
    if not missing:
        return None
    folders = "worktree folder is" if missing == 1 else "worktree folders are"
    return (
        f"{repository.repo}: {missing} {folders} gone; "
        f"run: git -C {shlex.quote(str(path))} worktree prune"
    )


def repository_hints(worktrees: list[Worktree], now: datetime) -> list[str]:
    # One line per repository, in listing order, for a fetch this run that failed, for a
    # stale (or missing) fetch and for worktree folders git still lists but that are gone; the
    # last two name the git command to run in the main worktree. Each line is terminal_safe.
    by_repository: dict[Path, list[Worktree]] = {}
    for worktree in worktrees:
        by_repository.setdefault(worktree.common_dir, []).append(worktree)
    hints: list[str] = []
    for common, repository_worktrees in by_repository.items():
        main = next((worktree for worktree in repository_worktrees if worktree.is_main), None)
        first = main or repository_worktrees[0]
        path = main.path if main is not None else common.parent
        missing = sum(1 for worktree in repository_worktrees if worktree.missing)
        hints.extend(
            hint
            for hint in (
                _fetch_failure(first),
                _fetch_hint(first, path, now),
                _prune_hint(first, missing, path),
            )
            if hint is not None
        )
    return [terminal_safe(hint) for hint in hints]
