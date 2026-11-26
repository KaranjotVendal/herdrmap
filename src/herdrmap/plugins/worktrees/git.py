from __future__ import annotations

import subprocess
from pathlib import Path

from herdrmap.plugins.worktrees.models import DefaultBranch, GitWorktree
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT = "git"
_READ_TIMEOUT_SECONDS = 10.0
_WRITE_TIMEOUT_SECONDS = 60.0
_LOCAL_BRANCH_PREFIX = "refs/heads/"
_REMOTE_PREFIX = "refs/remotes/origin/"
_REMOTE_HEAD = "refs/remotes/origin/HEAD"
_FALLBACK_DEFAULT_BRANCHES = ("main", "master")
# `git status --porcelain -z` marks a renamed or copied entry with R or C; its old path
# follows as the next NUL-separated field.
_RENAME_STATUS_LETTERS = frozenset("RC")


def _run(
    args: list[str], *, timeout: float = _READ_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    command = [_GIT, *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning(f"git timed out after {timeout}s: {' '.join(command)}")
        return None
    except OSError as e:
        logger.warning(f"git failed to run: {e}")
        return None


def _output(args: list[str]) -> str | None:
    completed = _run(args)
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout


def _repository(common_dir: Path) -> list[str]:
    return ["--git-dir", str(common_dir)]


def top_level(folder: Path) -> Path | None:
    # The root of the checkout holding `folder`; None outside a repository.
    output = _output(["-C", str(folder), "rev-parse", "--show-toplevel"])
    return Path(output.strip()).resolve() if output and output.strip() else None


def common_dir(folder: Path) -> Path | None:
    # The repository's shared .git folder, the same for all its worktrees.
    output = _output(["-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"])
    return Path(output.strip()).resolve() if output and output.strip() else None


def worktrees_from_porcelain(listing: str) -> list[GitWorktree]:
    # `git worktree list --porcelain`: blank-line separated records; the first is the main
    # worktree. Bare entries have no checkout and are left out.
    worktrees: list[GitWorktree] = []
    for position, record in enumerate(block for block in listing.split("\n\n") if block.strip()):
        fields: dict[str, str] = {}
        for line in record.splitlines():
            key, _separator, value = line.partition(" ")
            fields[key] = value
        if "worktree" not in fields or "bare" in fields:
            continue
        path = Path(fields["worktree"])
        branch = fields.get("branch")
        worktrees.append(
            GitWorktree(
                path=path.resolve(),
                head=fields.get("HEAD"),
                branch=branch.removeprefix(_LOCAL_BRANCH_PREFIX) if branch else None,
                is_main=position == 0,
                missing="prunable" in fields or not path.is_dir(),
            )
        )
    return worktrees


def list_worktrees(common: Path) -> list[GitWorktree]:
    output = _output([*_repository(common), "worktree", "list", "--porcelain"])
    return worktrees_from_porcelain(output) if output is not None else []


def _status(path: Path, untracked_mode: str) -> list[str] | None:
    # `git status` entries as porcelain lines ("?? notes.txt"); ignored files are left out.
    # Read without taking git's optional locks, so a session working there is never blocked.
    output = _output(
        [
            "--no-optional-locks",
            "-C",
            str(path),
            "status",
            "--porcelain=v1",
            f"--untracked-files={untracked_mode}",
            "-z",
        ]
    )
    if output is None:
        return None
    return _porcelain_entries(output)


def uncommitted_files(path: Path) -> list[str] | None:
    # Every changed and untracked file, each on its own line (for `worktree rm`'s listing).
    # None when git cannot tell.
    return _status(path, "all")


def uncommitted_count(path: Path) -> int | None:
    # How many entries `git status` shows, an untracked folder counting once: cheaper than
    # listing every file, and zero exactly when uncommitted_files is empty. None when git
    # cannot tell.
    entries = _status(path, "normal")
    return len(entries) if entries is not None else None


def _porcelain_entries(output: str) -> list[str]:
    fields = output.split("\0")
    entries: list[str] = []
    field_index = 0
    while field_index < len(fields):
        entry = fields[field_index]
        field_index += 1
        if len(entry) < 4:
            continue
        entries.append(entry)
        if _RENAME_STATUS_LETTERS.intersection(entry[:2]):
            field_index += 1
    return entries


def _ref_exists(common: Path, ref: str) -> bool:
    completed = _run([*_repository(common), "show-ref", "--verify", "--quiet", ref])
    return completed is not None and completed.returncode == 0


def default_branch(common: Path) -> DefaultBranch | None:
    # origin/HEAD's branch, else main, else master; with each of its local and remote-tracking
    # refs that exist.
    remote_head = _output([*_repository(common), "symbolic-ref", "-q", _REMOTE_HEAD])
    names = (
        [remote_head.strip().removeprefix(_REMOTE_PREFIX)]
        if remote_head and remote_head.strip()
        else list(_FALLBACK_DEFAULT_BRANCHES)
    )
    for name in names:
        refs = [
            ref for ref in (branch_ref(name), f"{_REMOTE_PREFIX}{name}") if _ref_exists(common, ref)
        ]
        if refs:
            return DefaultBranch(name=name, refs=refs)
    return None


def branch_ref(branch: str) -> str:
    # The full ref of a local branch, so a tag with the same name is never read instead.
    return f"{_LOCAL_BRANCH_PREFIX}{branch}"


def commits_ahead(common: Path, tip: str, base_refs: list[str]) -> list[str] | None:
    # The commits of `tip` on none of `base_refs`, newest first, one "<short hash> <subject>"
    # line each.
    output = _output(
        [*_repository(common), "log", "--format=%h %s", tip, "--not", *base_refs, "--"]
    )
    return [line for line in output.splitlines() if line] if output is not None else None


def is_ancestor(common: Path, tip: str, ref: str) -> bool:
    completed = _run([*_repository(common), "merge-base", "--is-ancestor", tip, ref])
    return completed is not None and completed.returncode == 0


def remove_worktree(common: Path, path: Path, *, force: bool) -> tuple[bool, str]:
    # `git worktree remove`: git itself refuses a worktree with changes unless forced.
    force_flag = ["--force"] if force else []
    completed = _run(
        [*_repository(common), "worktree", "remove", *force_flag, str(path)],
        timeout=_WRITE_TIMEOUT_SECONDS,
    )
    if completed is None:
        return False, "git did not finish"
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail


def delete_merged_branch(common: Path, branch: str) -> tuple[bool, str]:
    # `git branch -d` (never -D): git refuses a branch it does not see as merged.
    completed = _run([*_repository(common), "branch", "-d", branch], timeout=_WRITE_TIMEOUT_SECONDS)
    if completed is None:
        return False, "git did not finish"
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail
