from __future__ import annotations

import json
from pathlib import Path

import pytest
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner, Result
from worktree_repos import add_origin, commit, git, make_repository, push_branch, track

from herdrmap.core.models import Settings
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees.plugin import WorktreePlugin

# The keys of a worktree in `worktree ls --json` before trunks were added.
_EARLIER_KEYS = {
    "repo",
    "common_dir",
    "path",
    "branch",
    "head",
    "is_main",
    "missing",
    "uncommitted",
    "default_branch",
    "compared_to",
    "ahead",
    "merged",
    "merged_by",
    "merged_into",
    "owner",
    "owners",
    "on_default_branch",
    "orphan",
    "size_kib",
    "last_fetched",
    "has_remote",
    "fetched",
    "fetch_error",
    "fetch_skipped",
}
_TRUNK_KEYS = {"trunk", "trunk_source", "trunk_compared_to", "ahead_of_trunk"}
_VERDICT_KEYS = {
    "unpushed",
    "behind_trunk",
    "last_commit_at",
    "upstream",
    "upstream_gone",
    "precious_ignored",
    "folder_verdict",
    "folder_reason",
    "branch_verdict",
    "branch_done_by",
}


def _run(
    tmp_path: Path, shop: Path, arguments: list[str], settings: Settings | None = None
) -> Result:
    plugin = WorktreePlugin(
        settings or Settings(),
        size_cache_path=tmp_path / "cache" / "sizes.json",
        patch_id_cache_path=tmp_path / "cache" / "patch_ids.json",
        commit_fact_cache_path=tmp_path / "cache" / "commit_facts.json",
        fetch_record_path=tmp_path / "cache" / "fetches.json",
    )
    host = FakeTerminalHost(terminals=[make_terminal("t1", cwd=shop)])
    app = create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )
    return CliRunner().invoke(app, ["worktree", "ls", "--no-fetch", *arguments])


def _listed(result: Result) -> dict[Path, dict[str, object]]:
    assert result.exit_code == 0, result.output
    return {Path(worktree["path"]): worktree for worktree in json.loads(result.stdout)["worktrees"]}


def _trunk_lines(result: Result) -> list[str]:
    assert result.exit_code == 0, result.output
    return [line for line in result.stdout.splitlines() if ": trunk is " in line]


def _shop(parent: Path, trackers: dict[str, int], own_copies: int = 0) -> Path:
    # acme-shop with a bare origin and two pushed branches off main, release-2 (4 commits)
    # and release-3 (1 commit), each tracking its own copy. `trackers` says how many more local
    # branches track each upstream; `own_copies` more branches are pushed with -u.
    shop = make_repository(parent)
    add_origin(shop, parent)
    push_branch(shop, "release-2", 4)
    push_branch(shop, "release-3", 1)
    for upstream, count in trackers.items():
        for number in range(count):
            track(shop, f"{upstream.replace('/', '-')}-stream-{number}", upstream)
    for number in range(own_copies):
        push_branch(shop, f"stream-own-{number}", 1)
    return shop


@pytest.mark.parametrize(
    "trackers, own_copies, expected, line",
    [
        (
            {"origin/release-2": 2},
            0,
            ("release-2", "tracked", "origin/release-2"),
            "acme-shop: trunk is origin/release-2 (most branches track it)",
        ),
        ({"origin/release-2": 1}, 0, ("main", "default", "origin/main"), None),
        ({"origin/release-2": 1}, 3, ("main", "default", "origin/main"), None),
        (
            {"origin/release-3": 2, "origin/release-2": 2},
            0,
            ("release-2", "tracked", "origin/release-2"),
            "acme-shop: trunk is origin/release-2 (most branches track it)",
        ),
        ({"origin/release-2": 2, "origin/main": 2}, 0, ("main", "default", "origin/main"), None),
        (
            {"origin/release-2": 3, "origin/main": 2},
            0,
            ("release-2", "tracked", "origin/release-2"),
            "acme-shop: trunk is origin/release-2 (most branches track it)",
        ),
    ],
    ids=[
        "two-trackers",
        "one-tracker",
        "own-copies-do-not-count",
        "tie-goes-by-name",
        "tie-with-the-default-branch",
        "more-than-the-default-branch",
    ],
)
def test_the_trunk_is_worked_out_from_what_branches_track(
    tmp_path: Path,
    trackers: dict[str, int],
    own_copies: int,
    expected: tuple[str, str, str],
    line: str | None,
) -> None:
    shop = _shop(tmp_path, trackers, own_copies)

    listed = _listed(_run(tmp_path, shop, ["--json"]))[shop]
    lines = _trunk_lines(_run(tmp_path, shop, []))

    assert (listed["trunk"], listed["trunk_source"], listed["trunk_compared_to"]) == expected
    assert lines == ([line] if line is not None else [])


def test_ahead_of_trunk_counts_only_the_branch_s_own_commits(tmp_path: Path) -> None:
    shop = _shop(tmp_path, {"origin/release-2": 1})
    stream = (tmp_path / "acme-shop-checkout").resolve()
    git(
        shop,
        "worktree",
        "add",
        "-q",
        "--track",
        "-b",
        "stream-checkout",
        str(stream),
        "origin/release-2",
    )
    commit(stream, "checkout.txt", "checkout")

    listed = _listed(_run(tmp_path, shop, ["--json"]))

    assert set(listed[stream]) == _EARLIER_KEYS | _TRUNK_KEYS | _VERDICT_KEYS
    earlier = {
        key: listed[stream][key]
        for key in ("default_branch", "compared_to", "ahead", "merged", "merged_by")
    }
    assert earlier == {
        "default_branch": "main",
        "compared_to": "origin/main",
        "ahead": 5,
        "merged": False,
        "merged_by": None,
    }
    trunk = {key: listed[stream][key] for key in sorted(_TRUNK_KEYS)}
    assert trunk == {
        "ahead_of_trunk": 1,
        "trunk": "release-2",
        "trunk_compared_to": "origin/release-2",
        "trunk_source": "tracked",
    }


def test_a_trunk_that_is_the_default_branch_copies_its_values(tmp_path: Path) -> None:
    shop = _shop(tmp_path, {})
    stream = (tmp_path / "acme-shop-checkout").resolve()
    git(shop, "worktree", "add", "-q", "-b", "stream-checkout", str(stream))
    commit(stream, "checkout.txt", "checkout")

    listed = _listed(_run(tmp_path, shop, ["--json"]))

    for worktree in listed.values():
        assert (worktree["trunk"], worktree["trunk_source"]) == ("main", "default")
        assert worktree["trunk_compared_to"] == worktree["compared_to"]
        assert worktree["ahead_of_trunk"] == worktree["ahead"]
    assert listed[stream]["ahead_of_trunk"] == 1


@pytest.mark.parametrize(
    "configured, expected, line",
    [
        (
            "origin/release-3",
            ("release-3", "setting", "origin/release-3"),
            "acme-shop: trunk is origin/release-3 (set in config)",
        ),
        (
            "release-3",
            ("release-3", "setting", "origin/release-3"),
            "acme-shop: trunk is release-3 (set in config)",
        ),
        ("main", ("main", "setting", "origin/main"), None),
    ],
    ids=["remote-tracking", "branch-name", "default-branch"],
)
def test_the_setting_overrides_the_worked_out_trunk(
    tmp_path: Path, configured: str, expected: tuple[str, str, str], line: str | None
) -> None:
    shop = _shop(tmp_path, {"origin/release-2": 2})
    settings = Settings(worktree_trunks={shop: configured})

    listed = _listed(_run(tmp_path, shop, ["--json"], settings))[shop]
    lines = _trunk_lines(_run(tmp_path, shop, [], settings))

    assert (listed["trunk"], listed["trunk_source"], listed["trunk_compared_to"]) == expected
    assert lines == ([line] if line is not None else [])


def test_a_configured_remote_branch_not_fetched_yet_falls_back_to_the_local_branch(
    tmp_path: Path,
) -> None:
    shop = _shop(tmp_path, {"origin/release-2": 2})
    git(shop, "update-ref", "-d", "refs/remotes/origin/release-3")
    settings = Settings(worktree_trunks={shop: "origin/release-3"})

    result = _run(tmp_path, shop, ["--json"], settings)
    lines = _trunk_lines(_run(tmp_path, shop, [], settings))

    listed = _listed(result)[shop]
    assert (listed["trunk"], listed["trunk_source"], listed["trunk_compared_to"]) == (
        "release-3",
        "setting",
        "release-3",
    )
    assert lines == ["acme-shop: trunk is origin/release-3 (set in config)"]
    assert result.stderr == ""


def test_an_upstream_remote_named_by_a_path_with_a_space_never_costs_a_ref(
    tmp_path: Path,
) -> None:
    # A remote named by a path with a space, and a merge ref with one, which git prints as
    # it is in %(upstream) and %(upstream:remoteref).
    shop = make_repository(tmp_path)
    git(shop, "remote", "add", "origin", "/home/dev/acme shop.git")
    for branch, remote, merge_ref in (
        ("stream-checkout", "/home/dev/acme shop.git", "refs/heads/main"),
        ("stream-cart", "origin", "refs/heads/release 2"),
    ):
        git(shop, "branch", "-q", branch)
        git(shop, "config", f"branch.{branch}.remote", remote)
        git(shop, "config", f"branch.{branch}.merge", merge_ref)

    refs = worktree_git.repository_refs(shop / ".git")

    assert refs is not None
    assert set(refs.tips) == {
        "refs/heads/main",
        "refs/heads/stream-checkout",
        "refs/heads/stream-cart",
    }
    assert refs.upstreams["refs/heads/stream-cart"].merge_ref == "refs/heads/release 2"


def test_a_configured_branch_that_does_not_exist_warns_once_and_falls_back(
    tmp_path: Path,
) -> None:
    shop = _shop(tmp_path, {"origin/release-2": 2})
    settings = Settings(worktree_trunks={shop: "origin/release-9"})

    first = _run(tmp_path, shop, ["--json"], settings)
    second = _run(tmp_path, shop, ["--json"], settings)

    assert (_listed(first)[shop]["trunk"], _listed(first)[shop]["trunk_source"]) == (
        "release-2",
        "tracked",
    )
    assert first.stderr.splitlines() == [
        f"herdrmap: warning: worktree_trunks: origin/release-9 is not a branch in {shop}; "
        "using the worked-out trunk"
    ]
    assert second.stderr == ""
