from __future__ import annotations

import subprocess
from pathlib import Path

from herdrmap.core.models import FolderProblem
from herdrmap.utils.config import (
    GIT_BINARY,
    GIT_BRANCH_READ_TIMEOUT_SECONDS,
    GIT_FOLDER_CHECK_TIMEOUT_SECONDS,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT_ENTRY = ".git"
_GITDIR_PREFIX = "gitdir:"
# What git prints for a folder outside any repository it can read (lower case for matching).
_NOT_A_REPOSITORY = "not a git repository"


def current_branch(folder: Path, *, timeout: float = GIT_BRANCH_READ_TIMEOUT_SECONDS) -> str | None:
    # A folder outside any repository, a missing folder and a detached HEAD all make
    # symbolic-ref exit non-zero, which reads as "no branch"; so does a read that hangs or a
    # missing git.
    command = [GIT_BINARY, "-C", str(folder), "symbolic-ref", "-q", "--short", "HEAD"]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"git branch read timed out after {timeout}s folder={folder}")
        return None
    except OSError as e:
        logger.warning(f"git branch read failed folder={folder}: {e}")
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _nearest_git_entry(folder: Path) -> Path | None:
    # The nearest .git folder or file (a worktree's link to its repository) at or above
    # `folder`.
    return next(
        (
            candidate / _GIT_ENTRY
            for candidate in (folder, *folder.parents)
            if (candidate / _GIT_ENTRY).exists()
        ),
        None,
    )


def _gitdir_target_is_gone(git_entry: Path) -> bool:
    # A .git FILE ("gitdir: <path>", relative to the folder holding it) whose target folder no
    # longer exists: a worktree whose repository record was removed or pruned.
    if not git_entry.is_file():
        return False
    try:
        first = git_entry.read_text(encoding="utf-8").splitlines()[:1]
    except OSError, UnicodeDecodeError:
        return False
    if not first or not first[0].startswith(_GITDIR_PREFIX):
        return False
    target = Path(first[0].removeprefix(_GITDIR_PREFIX).strip())
    if not target.is_absolute():
        target = git_entry.parent / target
    return not target.exists()


def folder_problem(
    folder: Path,
    *,
    timeout: float = GIT_FOLDER_CHECK_TIMEOUT_SECONDS,
    git_binary: str = GIT_BINARY,
) -> FolderProblem | None:
    # MISSING when the folder is gone. NOT_A_WORK_TREE when a .git entry at or above it says it
    # was in a repository and either that is a .git file whose gitdir target is gone, or git
    # says the folder is not a git repository. Any other git failure (dubious ownership, a
    # corrupt index), a read that hangs, and a folder that was never in a repository report no
    # problem. Reads only, without git's optional locks.
    if not folder.is_dir():
        return FolderProblem.MISSING
    git_entry = _nearest_git_entry(folder)
    if git_entry is None:
        return None
    if _gitdir_target_is_gone(git_entry):
        return FolderProblem.NOT_A_WORK_TREE
    command = [
        git_binary,
        "--no-optional-locks",
        "-C",
        str(folder),
        "rev-parse",
        "--is-inside-work-tree",
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"git folder check timed out after {timeout}s folder={folder}")
        return None
    except OSError as e:
        logger.warning(f"git folder check failed folder={folder}: {e}")
        return None
    if completed.returncode == 0:
        return None
    if _NOT_A_REPOSITORY in completed.stderr.lower():
        return FolderProblem.NOT_A_WORK_TREE
    logger.debug(
        f"git folder check failed with code {completed.returncode} folder={folder}: "
        f"{completed.stderr.strip()}"
    )
    return None


class GitBranchReader:
    # The git implementation of BranchReader.
    def current_branch(self, folder: Path) -> str | None:
        return current_branch(folder)

    def folder_problem(self, folder: Path) -> FolderProblem | None:
        return folder_problem(folder)
