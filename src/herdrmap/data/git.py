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
# The file in a linked worktree's git folder that names the repository's common git folder.
_COMMONDIR_FILE = "commondir"
# A git folder's config file, its [core] section and the key that marks a bare repository.
_CONFIG_FILE = "config"
_CORE_SECTION = "[core]"
_BARE_KEY = "bare"
_TRUE_VALUES = {"true", "yes", "on", "1"}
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


def _gitdir_of(git_entry: Path) -> Path | None:
    # The folder a .git FILE points at ("gitdir: <path>", relative to the folder holding the
    # file); None when the file is unreadable or has no gitdir line.
    try:
        first = git_entry.read_text(encoding="utf-8").splitlines()[:1]
    except OSError, UnicodeDecodeError:
        return None
    if not first or not first[0].startswith(_GITDIR_PREFIX):
        return None
    target = Path(first[0].removeprefix(_GITDIR_PREFIX).strip())
    return target if target.is_absolute() else git_entry.parent / target


def _common_dir_of(gitdir: Path) -> Path | None:
    # The repository's common git folder for a linked worktree's git folder (its "commondir"
    # file, relative to the git folder); the git folder itself when it has no such file (a
    # submodule or a separate git folder). None when the file is unreadable or empty.
    commondir_file = gitdir / _COMMONDIR_FILE
    if not commondir_file.is_file():
        return gitdir
    try:
        lines = commondir_file.read_text(encoding="utf-8").splitlines()[:1]
    except OSError, UnicodeDecodeError:
        return None
    if not lines or not lines[0].strip():
        return None
    common = Path(lines[0].strip())
    return common if common.is_absolute() else (gitdir / common).resolve()


def _is_bare(git_folder: Path) -> bool:
    # Whether the git folder's config sets core.bare to true (a plain text read, not git's own
    # config parser: enough for the files git writes). Raises OSError when it is unreadable.
    section = ""
    for raw_line in git_folder.joinpath(_CONFIG_FILE).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("["):
            section = line.lower()
            continue
        key, separator, value = line.partition("=")
        if (
            section == _CORE_SECTION
            and separator
            and key.strip().lower() == _BARE_KEY
            and value.strip().lower() in _TRUE_VALUES
        ):
            return True
    return False


def _unresolved_form(folder: Path, resolved: Path) -> Path:
    # `resolved` written under the nearest ancestor of `folder` whose resolved form holds it, so
    # a folder reached through a symlink gives a main folder reached through the same symlink;
    # `resolved` itself when no ancestor does.
    for ancestor in (folder, *folder.parents):
        resolved_ancestor = ancestor.resolve()
        if resolved.is_relative_to(resolved_ancestor):
            return ancestor / resolved.relative_to(resolved_ancestor)
    return resolved


def _main_folder_of(folder: Path) -> Path | None:
    git_entry = _nearest_git_entry(folder)
    if git_entry is None:
        return None
    if git_entry.is_dir():
        return None if _is_bare(git_entry) else git_entry.parent
    linked_gitdir = _gitdir_of(git_entry)
    if linked_gitdir is None or not linked_gitdir.is_dir():
        return None
    gitdir = linked_gitdir.resolve()
    common_dir = _common_dir_of(gitdir)
    if common_dir is None:
        return None
    if common_dir == gitdir:
        return git_entry.parent
    if common_dir.name != _GIT_ENTRY or not common_dir.is_dir() or _is_bare(common_dir):
        return None
    return _unresolved_form(folder, common_dir.parent)


def main_folder(folder: Path) -> Path | None:
    # The main working folder of the repository `folder` is in, read from files only (no git
    # process): the folder holding the nearest .git folder; for a linked worktree (a .git file
    # whose gitdir has a "commondir"), the folder holding the common .git folder. A .git file
    # without a commondir (a submodule) gives the folder holding that file. A worktree's main
    # folder is written through the same symlinks as `folder` where they lead to it (else it
    # is the resolved path git recorded); a plain repository's is an ancestor of `folder` as
    # given. None outside a repository, for a bare repository (a common git folder not named
    # .git, or one whose config says core.bare = true, even when named .git) or any other
    # layout, and when anything is unreadable.
    try:
        return _main_folder_of(folder)
    except (OSError, RuntimeError) as e:
        # RuntimeError: a symlink loop while resolving a path.
        logger.debug(f"main folder not read folder={folder}: {e}")
        return None


def _gitdir_target_is_gone(git_entry: Path) -> bool:
    # A .git FILE ("gitdir: <path>", relative to the folder holding it) whose target folder no
    # longer exists: a worktree whose repository record was removed or pruned.
    if not git_entry.is_file():
        return False
    target = _gitdir_of(git_entry)
    return target is not None and not target.exists()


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
