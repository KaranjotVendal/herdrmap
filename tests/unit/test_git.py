from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from herdrmap.data.git import current_branch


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
