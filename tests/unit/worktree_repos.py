from __future__ import annotations

import subprocess
from pathlib import Path


def git(folder: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(folder), *args], check=True, capture_output=True, text=True
    )
    return completed.stdout


def make_repository(parent: Path, name: str = "acme-shop") -> Path:
    # A throwaway repository on branch main with one commit.
    repository = parent / name
    repository.mkdir(parents=True)
    git(repository, "init", "-q", "-b", "main")
    git(repository, "config", "user.name", "Dev")
    git(repository, "config", "user.email", "dev@example.com")
    commit(repository, "README.md", "start")
    return repository.resolve()


def commit(folder: Path, filename: str, message: str) -> None:
    (folder / filename).write_text(f"{message}\n")
    git(folder, "add", filename)
    git(folder, "commit", "-q", "-m", message)


def add_worktree(repository: Path, name: str, branch: str | None) -> Path:
    path = repository.parent / name
    if branch is None:
        git(repository, "worktree", "add", "-q", "--detach", str(path))
    else:
        git(repository, "worktree", "add", "-q", "-b", branch, str(path))
    return path.resolve()


def squash_merge(repository: Path, branch: str, message: str) -> None:
    # `git merge --squash` on the checked-out branch, then one commit with the whole change.
    git(repository, "merge", "-q", "--squash", branch)
    git(repository, "commit", "-q", "-m", message)


def add_origin(repository: Path, parent: Path) -> Path:
    # A throwaway bare "origin" under `parent`, with the repository's main pushed to it and
    # origin/HEAD pointing at main.
    origin = parent / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    git(repository, "remote", "add", "origin", str(origin))
    git(repository, "push", "-q", "-u", "origin", "main")
    git(repository, "remote", "set-head", "origin", "main")
    return origin


def branches(repository: Path) -> list[str]:
    return git(repository, "branch", "--format=%(refname:short)").split()
