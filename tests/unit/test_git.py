from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest
from worktree_repos import add_worktree, git, make_repository

from herdrmap.core.models import FolderProblem
from herdrmap.data.git import current_branch, folder_problem, main_folder


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    folder = tmp_path / "acme-shop"
    folder.mkdir()
    _git(folder, "init", "-q", "-b", "checkout-flow")
    _git(
        folder,
        "-c",
        "user.name=Dev",
        "-c",
        "user.email=dev@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "start",
    )
    return folder


def test_the_checked_out_branch_is_read(repository: Path) -> None:
    assert current_branch(repository) == "checkout-flow"


def test_a_detached_head_has_no_branch(repository: Path) -> None:
    _git(repository, "checkout", "-q", "--detach")

    assert current_branch(repository) is None


@pytest.mark.parametrize("folder_name", ["plain-folder", "missing-folder"])
def test_a_folder_outside_a_repository_has_no_branch(tmp_path: Path, folder_name: str) -> None:
    folder = tmp_path / folder_name
    if folder_name == "plain-folder":
        folder.mkdir()

    assert current_branch(folder) is None


@pytest.mark.parametrize(
    "case, expected",
    [
        ("work-tree", None),
        ("subfolder", None),
        ("plain-folder", None),
        ("missing", FolderProblem.MISSING),
        ("pruned-worktree", FolderProblem.NOT_A_WORK_TREE),
    ],
)
def test_folder_problem(
    repository: Path, tmp_path: Path, case: str, expected: FolderProblem | None
) -> None:
    folders = {
        "work-tree": repository,
        "subfolder": repository / "src",
        "plain-folder": tmp_path / "notes",
        "missing": tmp_path / "gone",
        "pruned-worktree": tmp_path / "acme-shop-checkout" / "src",
    }
    (repository / "src").mkdir()
    (tmp_path / "notes").mkdir()
    # A worktree whose repository record is gone: its .git file points nowhere.
    stale = tmp_path / "acme-shop-checkout"
    (stale / "src").mkdir(parents=True)
    (stale / ".git").write_text(f"gitdir: {repository}/.git/worktrees/acme-shop-checkout\n")

    assert folder_problem(folders[case]) is expected


def _stand_in_git(folder: Path, stderr: str) -> Path:
    # A stand-in git that fails every command with `stderr`, as git does with exit 128.
    script = folder / "git"
    script.write_text(f"#!/bin/sh\necho '{stderr}' >&2\nexit 128\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@pytest.mark.parametrize(
    "stderr, git_entry, expected",
    [
        (
            "fatal: not a git repository (or any of the parent directories): .git",
            "folder",
            FolderProblem.NOT_A_WORK_TREE,
        ),
        (
            "fatal: Not A Git Repository: /home/dev/acme-shop/.git",
            "folder",
            FolderProblem.NOT_A_WORK_TREE,
        ),
        (
            "fatal: detected dubious ownership in repository at '/home/dev/acme-shop'",
            "folder",
            None,
        ),
        ("error: bad signature 0x00000000\nfatal: index file corrupt", "folder", None),
        ("fatal: not a git repository (or any of the parent directories): .git", None, None),
        (
            "fatal: detected dubious ownership in repository",
            "file-target-gone",
            FolderProblem.NOT_A_WORK_TREE,
        ),
        ("fatal: detected dubious ownership in repository", "file-target-present", None),
    ],
    ids=[
        "not-a-repository",
        "not-a-repository-any-case",
        "dubious-ownership-is-unknown",
        "corrupt-index-is-unknown",
        "never-in-a-repository",
        "gitdir-target-gone",
        "gitdir-target-present",
    ],
)
def test_folder_problem_reads_why_git_failed(
    tmp_path: Path, stderr: str, git_entry: str | None, expected: FolderProblem | None
) -> None:
    folder = tmp_path / "acme-shop"
    folder.mkdir()
    if git_entry == "folder":
        (folder / ".git").mkdir()
    elif git_entry is not None:
        target = tmp_path / "repository-record"
        if git_entry == "file-target-present":
            target.mkdir()
        (folder / ".git").write_text(f"gitdir: {target}\n")
    git = _stand_in_git(tmp_path, stderr)

    assert folder_problem(folder, git_binary=str(git)) is expected


@pytest.mark.parametrize(
    "layout, expected",
    [
        ("repository", "acme-shop"),
        ("repository-subfolder", "acme-shop"),
        ("worktree", "acme-shop"),
        ("worktree-subfolder", "acme-shop"),
        ("not-in-git", None),
        ("gitdir-gone", None),
        ("not-a-gitdir-line", None),
        ("bare-common-dir", None),
        ("bare-repository-named-dot-git", None),
    ],
)
def test_main_folder(tmp_path: Path, layout: str, expected: str | None) -> None:
    repository = make_repository(tmp_path)
    worktree = add_worktree(repository, "acme-shop-checkout", "checkout-flow")
    loose = (tmp_path / "loose").resolve()
    loose.mkdir()
    bare_gitdir = tmp_path / "acme-shop.git" / "worktrees" / "checkout"
    bare_gitdir.mkdir(parents=True)
    (bare_gitdir / "commondir").write_text("../..\n")
    git_files = {
        "gitdir-gone": f"gitdir: {tmp_path / 'gone' / '.git' / 'worktrees' / 'checkout'}\n",
        "not-a-gitdir-line": "something else\n",
        "bare-common-dir": f"gitdir: {bare_gitdir}\n",
    }
    if layout in git_files:
        (loose / ".git").write_text(git_files[layout])
    if layout == "bare-repository-named-dot-git":
        git(loose, "init", "-q", "--bare", ".git")
    (repository / "src").mkdir()
    (worktree / "src").mkdir()
    folders = {
        "repository": repository,
        "repository-subfolder": repository / "src",
        "worktree": worktree,
        "worktree-subfolder": worktree / "src",
    }

    found = main_folder(folders.get(layout, loose))

    assert found == (None if expected is None else tmp_path.resolve() / expected)


def test_a_worktree_reached_through_a_symlink_gives_its_main_folder_through_it(
    tmp_path: Path,
) -> None:
    repository = make_repository(tmp_path / "real")
    add_worktree(repository, "acme-shop-checkout", "checkout-flow")
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path / "real")

    assert main_folder(linked / "acme-shop-checkout") == linked / "acme-shop"
