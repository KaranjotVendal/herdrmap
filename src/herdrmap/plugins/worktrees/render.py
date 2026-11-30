from __future__ import annotations

import shlex
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    FolderReason,
    FolderVerdict,
    MergedBy,
    PreciousFile,
    RemovalPlan,
    TrunkSource,
    Worktree,
)
from herdrmap.utils.config import TEXT_COLUMN_MAX_CELLS
from herdrmap.utils.text import aligned_rows, fit_cells, terminal_safe

_MISSING = "-"
_UNKNOWN = "?"
# How many hex digits name a commit in text ("(detached 1a2b3c4d)").
_SHORT_COMMIT_LENGTH = 8
_HEADINGS = [
    "REPO",
    "BRANCH",
    "OWNER",
    "DIRTY",
    "UNPUSHED",
    "VS TRUNK",
    "LAST COMMIT",
    "FOLDER",
    "STATE",
    "PATH",
]
# Shown only with --size, just before PATH.
_SIZE_HEADING = "SIZE"
# The columns cut to TEXT_COLUMN_MAX_CELLS: repo, branch and owner (PATH, the last, is whole).
_CUT_COLUMNS = frozenset({0, 1, 2})
_MAIN_FOLDER_LABEL = " (main folder)"
_SHOWN_FILES = 20
_SHOWN_COMMITS = 50
# The rebuildable ignored paths the rm summary names before "and N more".
_SHOWN_REBUILDABLE = 10
_KIB_PER_MIB = 1024
_KIB_PER_GIB = 1024 * 1024
# The gone folders a prune line names before "and N more".
_SHOWN_GONE_FOLDERS = 5
# A repository with a remote whose default branch was last checked against it longer ago than
# this (or never) gets a freshness line under the table: merged and ahead are only as fresh
# as that check.
STALE_CHECK_SECONDS = 3600
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_SECONDS_PER_DAY = 86400
# LAST COMMIT counts days below this many, then months (an average month) below
# _MONTHS_SHOWN_AS_MONTHS, then whole years.
_DAYS_SHOWN_AS_DAYS = 60
_SECONDS_PER_MONTH = 365.25 / 12 * _SECONDS_PER_DAY
_MONTHS_SHOWN_AS_MONTHS = 24
_MONTHS_PER_YEAR = 12
# The smallest month and year counts shown, so an age never reads less than the unit before.
_FEWEST_MONTHS = 2
_FEWEST_YEARS = 2
_FETCH_SUGGESTION = "(run herdrmap worktree ls --fetch)"
_TRUNK_REASONS = {
    TrunkSource.TRACKED: "most branches track it",
    TrunkSource.SETTING: "set in config",
}
_MERGED_SUMMARY = {
    MergedBy.GIT: "merged",
    MergedBy.SQUASH: "merged (squashed)",
    MergedBy.REBASE: "merged (rebased)",
    MergedBy.NO_CHANGES: "merged (no changes of its own)",
    MergedBy.PULL_REQUEST: "merged (pull request)",
}
_FOLDER_TEXT = {
    FolderVerdict.SAFE: "safe",
    FolderVerdict.ASK: "ask",
    FolderVerdict.KEEP: "keep",
    FolderVerdict.IN_USE: "in use",
}
_FOLDER_REASON_TEXT = {
    FolderReason.MAIN_FOLDER: "main folder",
    FolderReason.GONE: "gone",
    FolderReason.UNKNOWN: "unknown",
    FolderReason.UNCOMMITTED: "uncommitted",
    FolderReason.UNPUSHED: "unpushed",
}
# How a done branch was merged, after "done"; plain ancestry (MergedBy.GIT) adds nothing.
_DONE_BY_TEXT = {
    MergedBy.SQUASH: "squash",
    MergedBy.REBASE: "rebase",
    MergedBy.NO_CHANGES: "empty",
    MergedBy.PULL_REQUEST: "pr",
}


def _count(value: int | None) -> str:
    # A count git could not read is unknown, never zero.
    return _UNKNOWN if value is None else str(value)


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


def _vs_trunk(worktree: Worktree) -> str:
    # "+ahead -behind" against the trunk; nothing to compare for a detached HEAD or a base
    # branch (the trunk's or the default branch's own), as branch_verdict treats them.
    if worktree.branch is None or worktree.branch in {worktree.trunk, worktree.default_branch}:
        return _MISSING
    return f"+{_count(worktree.ahead_of_trunk)} -{_count(worktree.behind_trunk)}"


def _commit_age(seconds: float) -> str:
    # "now" under a minute, then whole minutes, hours, days (under 60), months (under 24),
    # else years. A commit dated in the future (a skewed clock) is "now". The shown number
    # never shrinks where the unit changes: 59d is followed by 2mo (not 1mo), 23mo by 2y.
    if seconds < _SECONDS_PER_MINUTE:
        return "now"
    if seconds < _SECONDS_PER_HOUR:
        return f"{int(seconds // _SECONDS_PER_MINUTE)}m"
    if seconds < _SECONDS_PER_DAY:
        return f"{int(seconds // _SECONDS_PER_HOUR)}h"
    days = int(seconds // _SECONDS_PER_DAY)
    if days < _DAYS_SHOWN_AS_DAYS:
        return f"{days}d"
    months = max(_FEWEST_MONTHS, int(seconds // _SECONDS_PER_MONTH))
    if months < _MONTHS_SHOWN_AS_MONTHS:
        return f"{months}mo"
    return f"{max(_FEWEST_YEARS, months // _MONTHS_PER_YEAR)}y"


def _last_commit(worktree: Worktree, now: datetime) -> str:
    if worktree.last_commit_at is None:
        return _UNKNOWN
    return _commit_age((now - worktree.last_commit_at).total_seconds())


def _folder(worktree: Worktree) -> str:
    verdict = _FOLDER_TEXT[worktree.folder_verdict]
    if worktree.folder_verdict is not FolderVerdict.KEEP or worktree.folder_reason is None:
        return verdict
    return f"{verdict}: {_FOLDER_REASON_TEXT[worktree.folder_reason]}"


def _state(worktree: Worktree) -> str:
    verdict = worktree.branch_verdict
    if verdict is None:
        return _MISSING
    done_by = _DONE_BY_TEXT.get(worktree.branch_done_by) if worktree.branch_done_by else None
    if verdict is BranchVerdict.DONE and done_by is not None:
        return f"{verdict.value} ({done_by})"
    return verdict.value


def branch_text(worktree: Worktree) -> str:
    if worktree.branch is not None:
        return worktree.branch
    return f"(detached {worktree.head[:_SHORT_COMMIT_LENGTH]})" if worktree.head else "(detached)"


def _row(worktree: Worktree, now: datetime, *, with_sizes: bool) -> list[str]:
    path = str(worktree.path) + (_MAIN_FOLDER_LABEL if worktree.is_main else "")
    size = [_size(worktree)] if with_sizes else []
    return [
        worktree.repo,
        branch_text(worktree),
        _owner(worktree),
        _count(worktree.uncommitted),
        _count(worktree.unpushed),
        _vs_trunk(worktree),
        _last_commit(worktree, now),
        _folder(worktree),
        _state(worktree),
        *size,
        path,
    ]


def _table_cells(row: list[str]) -> list[str]:
    # Every cell terminal_safe, and the repo, branch and owner cut to TEXT_COLUMN_MAX_CELLS.
    return [
        fit_cells(cell, TEXT_COLUMN_MAX_CELLS) if column in _CUT_COLUMNS else terminal_safe(cell)
        for column, cell in enumerate(row)
    ]


def worktree_table(worktrees: list[Worktree], *, now: datetime, with_sizes: bool = False) -> str:
    """The `worktree ls` table: one row per worktree whose folder exists (gone folders are
    the prune lines of repository_hints), LAST COMMIT aged against `now`, and a SIZE column
    only `with_sizes`."""
    shown = [worktree for worktree in worktrees if not worktree.missing]
    if not shown:
        return "no worktrees found"
    headings = [*_HEADINGS[:-1], _SIZE_HEADING, _HEADINGS[-1]] if with_sizes else _HEADINGS
    rows = [
        headings,
        *(_table_cells(_row(worktree, now, with_sizes=with_sizes)) for worktree in shown),
    ]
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


def _unpushed_lines(plan: RemovalPlan) -> list[str]:
    if plan.live_owners:
        # Not read for a folder in use, which rm refuses whatever they are.
        return ["Unpushed commits: not checked (in use)"]
    if plan.unpushed_commits is None:
        return ["Unpushed commits: unknown (git could not read them)"]
    return [
        f"Unpushed commits: {len(plan.unpushed_commits)}",
        *_limited(plan.unpushed_commits, _SHOWN_COMMITS),
    ]


def size_text(size_kib: int | None) -> str:
    # A disk use for people: "12K", "3.4M", "1.2G"; "?" when it could not be measured.
    if size_kib is None:
        return _UNKNOWN
    if size_kib < _KIB_PER_MIB:
        return f"{size_kib}K"
    if size_kib < _KIB_PER_GIB:
        return f"{size_kib / _KIB_PER_MIB:.1f}M"
    return f"{size_kib / _KIB_PER_GIB:.1f}G"


def precious_file_lines(files: list[PreciousFile]) -> list[str]:
    """Each precious ignored path with its size, as `worktree rm` lists them; not yet
    terminal-safe."""
    return _limited(
        [f"{size_text(entry.size_kib):>7}  {entry.path}" for entry in files], _SHOWN_FILES
    )


def _ignored_lines(plan: RemovalPlan) -> list[str]:
    # The ignored files `git worktree remove` deletes with the folder: the precious ones with
    # their sizes, the rebuildable ones by name on one line.
    if plan.precious_files is None or plan.rebuildable_ignored is None:
        return ["Ignored files: unknown (git could not read them)"]
    lines: list[str] = []
    if plan.precious_files:
        lines.append(f"Precious ignored files: {len(plan.precious_files)}")
        lines.extend(precious_file_lines(plan.precious_files))
    if plan.rebuildable_ignored:
        shown = ", ".join(plan.rebuildable_ignored[:_SHOWN_REBUILDABLE])
        more = len(plan.rebuildable_ignored) - _SHOWN_REBUILDABLE
        lines.append(
            f"Rebuildable ignored files: {shown}" + (f" and {more} more" if more > 0 else "")
        )
    return lines


def _short_commit(commit: str | None) -> str:
    return commit[:_SHORT_COMMIT_LENGTH] if commit else _UNKNOWN


def _branch_line(plan: RemovalPlan, *, yes: bool) -> str:
    branch = plan.worktree.branch
    if branch is None:
        return "No branch to delete (detached HEAD)."
    if plan.delete_branch:
        return (
            f"Branch {branch} will also be deleted (it is done; only while at "
            f"{_short_commit(plan.branch_commit)})."
        )
    stale = plan.stale_remote
    if stale is not None and yes:
        return (
            f"Branch {branch} is stale (its remote branch {stale.shown_as} is at "
            f"{_short_commit(stale.commit)}, with no commits for {stale.idle_days} days); both "
            "will be kept: --yes never deletes a remote branch."
        )
    if stale is not None:
        return (
            f"Branch {branch} is stale: its remote branch {stale.shown_as} is at "
            f"{_short_commit(stale.commit)}, with no commits for {stale.idle_days} days; after the "
            f"removal you are asked whether to delete it on {stale.remote} and here."
        )
    return f"Branch {branch} will be kept ({plan.branch_kept_because})."


def removal_summary(plan: RemovalPlan, *, yes: bool = False) -> str:
    # Exactly what removing the worktree would lose; `yes` is rm's --yes, which never deletes
    # a stale branch's remote branch.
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
        lines.extend(_unpushed_lines(plan))
        lines.extend(_ignored_lines(plan))
    lines.append(_branch_line(plan, yes=yes))
    return "\n".join(terminal_safe(line) for line in lines)


def _listing_failure(repository: Worktree) -> str | None:
    if repository.listing_error is None:
        return None
    return f"{repository.repo}: {repository.listing_error}; gone branches may show as present"


def _fetch_failure(repository: Worktree) -> str | None:
    if repository.fetched is not False:
        return None
    return (
        f"{repository.repo}: fetch failed ({repository.fetch_error}); showing what git already knew"
    )


def _age_text(seconds: float) -> str:
    # "12m", "3h" or "5d": whole minutes under an hour, whole hours under a day, else days.
    if seconds < _SECONDS_PER_HOUR:
        return f"{int(max(seconds, 0) // _SECONDS_PER_MINUTE)}m"
    if seconds < _SECONDS_PER_DAY:
        return f"{int(seconds // _SECONDS_PER_HOUR)}h"
    return f"{int(seconds // _SECONDS_PER_DAY)}d"


@dataclass(frozen=True)
class _StaleRepository:
    # One repository whose picture of its default branch is older than STALE_CHECK_SECONDS:
    # its name, the age (None when never fetched), whether `ls --fetch` refreshes it, and
    # the line shown when it is the only one.
    repo: str
    age_seconds: float | None
    fetchable: bool
    line: str


def _stale_repository(repository: Worktree, path: Path, now: datetime) -> _StaleRepository | None:
    # None when it was fetched within STALE_CHECK_SECONDS or has no remote. Its line's advice
    # clears it: `ls --fetch` when the default branch is compared with a remote-tracking ref
    # (what herdrmap fetches), else a plain git fetch. The ref is named only when the time is
    # herdrmap's own fetch of it.
    if not repository.has_remote:
        return None
    compared_to = repository.compared_to
    fetchable = compared_to is not None and compared_to != repository.default_branch
    suggestion = _FETCH_SUGGESTION if fetchable else f"(run: git -C {shlex.quote(str(path))} fetch)"
    if repository.last_fetched is None:
        never = f"never checked against {compared_to} here" if fetchable else "never fetched"
        return _StaleRepository(
            repository.repo, None, fetchable, f"{repository.repo}: {never} {suggestion}"
        )
    age = (now - repository.last_fetched).total_seconds()
    if age < STALE_CHECK_SECONDS:
        return None
    if fetchable and repository.last_fetch_recorded:
        checked = f"checked against {compared_to} {_age_text(age)} ago"
    else:
        checked = f"last fetched {_age_text(age)} ago"
    return _StaleRepository(
        repository.repo, age, fetchable, f"{repository.repo}: {checked} {suggestion}"
    )


def _freshness_lines(stale: list[_StaleRepository]) -> list[str]:
    # One repository keeps its own line. Several share one summary line (the youngest age as
    # the floor, the oldest repository and its age), plus the own line of each one that
    # `ls --fetch` cannot refresh.
    if len(stale) <= 1:
        return [repository.line for repository in stale]
    ages = [repository.age_seconds for repository in stale]
    oldest = next((repository for repository in stale if repository.age_seconds is None), None)
    if oldest is None:
        oldest = max(stale, key=lambda repository: repository.age_seconds or 0.0)
    oldest_age = _age_text(oldest.age_seconds) if oldest.age_seconds is not None else "never"
    known_ages = [age for age in ages if age is not None]
    checked = f"last checked {_age_text(min(known_ages))}+ ago" if known_ages else "never checked"
    summary = (
        f"{len(stale)} repos {checked} (oldest {oldest.repo}, {oldest_age}); "
        "run herdrmap worktree ls --fetch"
    )
    return [summary, *(repository.line for repository in stale if not repository.fetchable)]


def _folder_names(paths: list[Path]) -> list[str]:
    # Each folder's last path part, or "<parent>/<name>" for a name two of them share.
    name_counts = Counter(path.name for path in paths)
    return [
        f"{path.parent.name}/{path.name}" if name_counts[path.name] > 1 else path.name
        for path in paths
    ]


def _prune_line(repository: Worktree, gone: list[Worktree], path: Path) -> str | None:
    # One line per repository for every gone folder: their folder names (at most
    # _SHOWN_GONE_FOLDERS, then "and N more") and the git command that tidies git's record.
    if not gone:
        return None
    names = _folder_names([worktree.path for worktree in gone])
    listed = ", ".join(names[:_SHOWN_GONE_FOLDERS])
    if len(names) > _SHOWN_GONE_FOLDERS:
        listed += f" and {len(names) - _SHOWN_GONE_FOLDERS} more"
    folders = "folder" if len(names) == 1 else "folders"
    return (
        f"{repository.repo}: {len(names)} {folders} gone ({listed}); "
        f"run: git -C {shlex.quote(str(path))} worktree prune"
    )


def _trunk_line(repository: Worktree) -> str | None:
    # Only for a trunk that is not the default branch.
    reason = _TRUNK_REASONS.get(repository.trunk_source) if repository.trunk_source else None
    if reason is None or repository.trunk is None or repository.trunk == repository.default_branch:
        return None
    return f"{repository.repo}: trunk is {repository.trunk_shown_as or repository.trunk} ({reason})"


def repository_hints(worktrees: list[Worktree], now: datetime) -> list[str]:
    # The lines under the table, each kind in listing order: one per repository with gone
    # worktree folders (the command runs in the main worktree), one per trunk that is not the
    # default branch, one per fetch this run that failed and one per failed ls-remote listing,
    # then the freshness lines for the
    # repositories whose picture of the default branch is older than STALE_CHECK_SECONDS (or
    # never fetched). Each line is terminal_safe.
    by_repository: dict[Path, list[Worktree]] = {}
    for worktree in worktrees:
        by_repository.setdefault(worktree.common_dir, []).append(worktree)
    prune_lines: list[str] = []
    trunk_lines: list[str] = []
    fetch_failures: list[str] = []
    stale: list[_StaleRepository] = []
    for common, repository_worktrees in by_repository.items():
        main = next((worktree for worktree in repository_worktrees if worktree.is_main), None)
        first = main or repository_worktrees[0]
        path = main.path if main is not None else common.parent
        gone = [worktree for worktree in repository_worktrees if worktree.missing]
        for lines, line in (
            (prune_lines, _prune_line(first, gone, path)),
            (trunk_lines, _trunk_line(first)),
            (fetch_failures, _fetch_failure(first)),
            (fetch_failures, _listing_failure(first)),
        ):
            if line is not None:
                lines.append(line)
        stale_repository = _stale_repository(first, path, now)
        if stale_repository is not None:
            stale.append(stale_repository)
    hints = [*prune_lines, *trunk_lines, *fetch_failures, *_freshness_lines(stale)]
    return [terminal_safe(hint) for hint in hints]
