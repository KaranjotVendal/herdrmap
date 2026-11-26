from __future__ import annotations

import subprocess
from pathlib import Path

from herdrmap.utils.config import GIT_BINARY, GIT_BRANCH_READ_TIMEOUT_SECONDS
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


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


class GitBranchReader:
    # The git implementation of BranchReader.
    def current_branch(self, folder: Path) -> str | None:
        return current_branch(folder)
