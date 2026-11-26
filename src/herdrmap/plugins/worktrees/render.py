from __future__ import annotations

from herdrmap.plugins.worktrees.models import MergedBy, RemovalPlan, Worktree

_MISSING = "-"
_UNKNOWN = "?"
_COLUMN_GAP = "  "
_HEADINGS = ["REPO", "BRANCH", "OWNER", "DIRTY", "AHEAD", "MERGED", "SIZE", "PATH"]
_SHOWN_FILES = 20
_SHOWN_COMMITS = 50


def _count(value: int | None) -> str:
    # A count git could not read is unknown, never zero.
    return _UNKNOWN if value is None else str(value)


def _merged(worktree: Worktree) -> str:
    if worktree.merged is None:
        return "?"
    if worktree.merged_by is MergedBy.PULL_REQUEST:
        return "yes (PR)"
    return "yes" if worktree.merged else "no"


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


def worktree_table(worktrees: list[Worktree]) -> str:
    if not worktrees:
        return "no worktrees found"
    rows = [_HEADINGS, *(_row(worktree) for worktree in worktrees)]
    widths = [max(len(row[column]) for row in rows) for column in range(len(_HEADINGS))]
    return "\n".join(
        _COLUMN_GAP.join(
            cell.ljust(width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    )


def _limited(lines: list[str], limit: int) -> list[str]:
    shown = [f"  {line}" for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"  ... and {len(lines) - limit} more")
    return shown


def _files_lines(files: list[str] | None) -> list[str]:
    if files is None:
        return ["Uncommitted files: unknown (git could not read them)"]
    return [f"Uncommitted files: {len(files)}", *_limited(files, _SHOWN_FILES)]


def _commit_lines(plan: RemovalPlan) -> list[str]:
    base = plan.worktree.default_branch or "the default branch"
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
        lines.extend(_files_lines(plan.uncommitted_files))
        lines.extend(_commit_lines(plan))
    lines.append(_branch_line(plan))
    return "\n".join(lines)
