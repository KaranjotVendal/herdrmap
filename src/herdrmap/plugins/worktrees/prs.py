from __future__ import annotations

import json
import subprocess
from pathlib import Path

from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GH = "gh"
_GH_TIMEOUT_SECONDS = 20.0


_PULL_REQUEST_LIMIT = "20"


def merged_pull_request_heads(
    branch: str, repository_folder: Path, gh_binary: str = _GH
) -> list[str] | None:
    # The head commits of GitHub's merged pull requests whose head branch is `branch` (read
    # only: `gh pr list --head <branch> --state merged --json number,headRefOid`). None when
    # gh cannot answer.
    command = [
        gh_binary,
        "pr",
        "list",
        "--head",
        branch,
        "--state",
        "merged",
        "--json",
        "number,headRefOid",
        "--limit",
        _PULL_REQUEST_LIMIT,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GH_TIMEOUT_SECONDS,
            cwd=repository_folder,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning(f"gh could not check pull requests for {branch}: {e!r}")
        return None
    if completed.returncode != 0:
        logger.warning(f"gh pr list exited with code {completed.returncode} for {branch}")
        return None
    try:
        pull_requests = json.loads(completed.stdout)
    except json.JSONDecodeError:
        logger.warning(f"gh pr list printed unreadable output for {branch}")
        return None
    if not isinstance(pull_requests, list):
        return None
    return [
        pull_request["headRefOid"]
        for pull_request in pull_requests
        if isinstance(pull_request, dict) and isinstance(pull_request.get("headRefOid"), str)
    ]
