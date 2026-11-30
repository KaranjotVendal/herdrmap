from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import typer
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner, Result
from worktree_repos import (
    add_origin,
    add_worktree,
    branches,
    commit,
    git,
    make_repository,
    squash_merge,
)

from herdrmap.core.models import Settings, Terminal
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import cli as worktree_cli
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees.inventory import VerdictSettings
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.removal import delete_stale_branch, execute_removal, plan_removal

_REAL_GIT = shutil.which("git")
# Past the 30-day stale limit for a commit made during the test.
_IDLE_DAYS = 45
_STALE_QUESTION = (
    f"Its remote branch origin/old-search has no commits for {_IDLE_DAYS} days. "
    "Delete it on origin and here?"
)


def _later() -> datetime:
    return datetime.now(tz=UTC) + timedelta(days=_IDLE_DAYS)


def _app(
    tmp_path: Path, terminals: list[Terminal], settings: Settings | None, now: datetime | None
) -> typer.Typer:
    host = FakeTerminalHost(terminals=terminals)
    plugin = WorktreePlugin(
        settings or Settings(),
        size_cache_path=tmp_path / "sizes.json",
        patch_id_cache_path=tmp_path / "patch_ids.json",
        commit_fact_cache_path=tmp_path / "commit_facts.json",
        fetch_record_path=tmp_path / "fetches.json",
        wall_clock=(lambda: now) if now is not None else lambda: datetime.now(tz=UTC),
    )
    return create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )


def _run(
    tmp_path: Path,
    arguments: list[str],
    *,
    terminals: list[Terminal] | None = None,
    answer: str = "",
    settings: Settings | None = None,
    now: datetime | None = None,
) -> Result:
    return CliRunner().invoke(
        _app(tmp_path, terminals or [], settings, now), arguments, input=answer
    )


def _listed(result: Result) -> dict[Path, dict[str, object]]:
    assert result.exit_code == 0, result.output
    return {Path(worktree["path"]): worktree for worktree in json.loads(result.stdout)["worktrees"]}


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


def _done_by_ancestry(shop: Path) -> tuple[Path, str]:
    worktree = add_worktree(shop, "acme-shop-filters", "new-filters")
    commit(worktree, "filters.txt", "new filters")
    git(shop, "merge", "-q", "--ff-only", "new-filters")
    return worktree, "new-filters"


def _done_by_squash(shop: Path) -> tuple[Path, str]:
    worktree = add_worktree(shop, "acme-shop-checkout", "stream-checkout")
    commit(worktree, "checkout-one.txt", "checkout one")
    commit(worktree, "checkout-two.txt", "checkout two")
    squash_merge(shop, "stream-checkout", "checkout (squashed)")
    return worktree, "stream-checkout"


def _stale_branch(shop: Path, tmp_path: Path) -> tuple[Path, Path]:
    # A branch pushed with -u to a bare origin and not merged: stale once its commit is
    # older than the limit (the tests move the clock on).
    origin = add_origin(shop, tmp_path)
    worktree = add_worktree(shop, "acme-shop-search", "old-search")
    commit(worktree, "search.txt", "old search")
    git(worktree, "push", "-q", "-u", "origin", "old-search")
    return origin, worktree


def _moved_on_origin(origin: Path, tmp_path: Path) -> None:
    # A teammate pushes one more commit to origin's old-search.
    teammate = tmp_path / "teammate"
    git(tmp_path, "clone", "-q", "-b", "old-search", str(origin), str(teammate))
    git(teammate, "config", "user.name", "Teammate")
    git(teammate, "config", "user.email", "teammate@example.com")
    commit(teammate, "more-search.txt", "more search")
    git(teammate, "push", "-q", "origin", "old-search")


@pytest.mark.parametrize(
    "make_done, how, deleted_at_the_checked_commit",
    [(_done_by_ancestry, "merged", False), (_done_by_squash, "merged by squash", True)],
    ids=["ancestry", "squash"],
)
def test_a_done_branch_goes_with_git_branch_d_else_with_update_ref_at_the_checked_commit(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_done: Callable[[Path], tuple[Path, str]],
    how: str,
    *,
    deleted_at_the_checked_commit: bool,
) -> None:
    worktree, branch = make_done(shop)
    checked = git(shop, "rev-parse", branch).strip()
    deleted_at: list[str] = []
    real_delete_branch_at = worktree_git.delete_branch_at

    def recorded_delete_branch_at(common: Path, name: str, commit_id: str) -> tuple[bool, str]:
        deleted_at.append(commit_id)
        return real_delete_branch_at(common, name, commit_id)

    monkeypatch.setattr(worktree_git, "delete_branch_at", recorded_delete_branch_at)

    result = _run(tmp_path, ["worktree", "rm", str(worktree), "--no-fetch"], answer="y\n")

    assert result.exit_code == 0, result.output
    assert f"Branch {branch} will also be deleted (it is done" in result.stdout
    assert f"Branch {branch} deleted ({how})." in result.stdout
    assert branch not in branches(shop)
    assert deleted_at == ([checked] if deleted_at_the_checked_commit else [])


@pytest.mark.parametrize(
    "make_done", [_done_by_ancestry, _done_by_squash], ids=["ancestry", "squash"]
)
def test_a_done_branch_that_moved_since_it_was_checked_is_kept(
    shop: Path, make_done: Callable[[Path], tuple[Path, str]]
) -> None:
    worktree, branch = make_done(shop)
    plan = plan_removal(worktree, [])
    assert plan is not None
    assert plan.delete_branch
    moved_to = git(shop, "commit-tree", "-p", branch, "-m", "moved", f"{branch}^{{tree}}").strip()
    git(shop, "update-ref", f"refs/heads/{branch}", moved_to)

    outcome = execute_removal(plan, force=False)

    assert outcome.removed
    assert outcome.branch_message == f"Branch {branch} kept: it moved since it was checked."
    assert git(shop, "rev-parse", branch).strip() == moved_to


def _on_the_default_branch(shop: Path, tmp_path: Path) -> tuple[Path, str, Settings]:
    git(shop, "checkout", "-q", "-b", "trunk-work")
    on_main = (tmp_path / "acme-shop-main").resolve()
    git(shop, "worktree", "add", "-q", str(on_main), "main")
    return on_main, "main", Settings()


def _on_the_trunk(shop: Path, tmp_path: Path) -> tuple[Path, str, Settings]:
    git(shop, "branch", "-q", "release-2")
    on_trunk = (tmp_path / "acme-shop-release").resolve()
    git(shop, "worktree", "add", "-q", str(on_trunk), "release-2")
    return on_trunk, "release-2", Settings(worktree_trunks={shop: "release-2"})


def _checked_out_elsewhere(shop: Path, tmp_path: Path) -> tuple[Path, str, Settings]:
    worktree, branch = _done_by_ancestry(shop)
    second = (tmp_path / "acme-shop-filters-again").resolve()
    git(shop, "worktree", "add", "-q", "-f", str(second), branch)
    return worktree, branch, Settings()


@pytest.mark.parametrize(
    "prepare, reason",
    [
        (_on_the_default_branch, "it is the default branch"),
        (_on_the_trunk, "it is the trunk"),
        (_checked_out_elsewhere, "it is checked out in another worktree"),
    ],
    ids=["default-branch", "trunk", "checked-out-elsewhere"],
)
def test_the_default_branch_the_trunk_and_a_branch_checked_out_elsewhere_are_never_deleted(
    tmp_path: Path,
    shop: Path,
    prepare: Callable[[Path, Path], tuple[Path, str, Settings]],
    reason: str,
) -> None:
    worktree, branch, settings = prepare(shop, tmp_path)

    result = _run(
        tmp_path, ["worktree", "rm", str(worktree), "--yes", "--no-fetch"], settings=settings
    )

    assert result.exit_code == 0, result.output
    assert f"Branch {branch} kept: {reason}." in result.stdout
    assert branch in branches(shop)


@pytest.mark.parametrize(
    "options, answer, asked, deleted",
    [
        ([], "y\ny\n", True, True),
        ([], "y\nn\n", True, False),
        (["--yes"], "", False, False),
        ([], "y\n", True, False),
    ],
    ids=["yes", "no", "yes-flag-never-asks", "no-answer-is-no"],
)
def test_a_stale_branch_goes_on_its_remote_and_here_only_when_the_person_says_yes(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    answer: str,
    *,
    asked: bool,
    deleted: bool,
) -> None:
    origin, worktree = _stale_branch(shop, tmp_path)
    shown = git(shop, "rev-parse", "origin/old-search").strip()[:8]
    monkeypatch.setattr(worktree_cli, "stderr_is_terminal", lambda: True)

    result = _run(
        tmp_path, ["worktree", "rm", str(worktree), *options], answer=answer, now=_later()
    )

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert f"its remote branch origin/old-search is at {shown}" in result.stdout
    assert (_STALE_QUESTION in result.stdout) is asked
    # The summary says what will happen: asked, or kept with --yes.
    assert ("after the removal you are asked" in result.stdout) is asked
    assert ("--yes never deletes a remote branch" in result.stdout) is not asked
    assert ("Deleting origin/old-search (up to 60s)..." in result.stderr) is deleted
    assert ("old-search" in branches(origin)) is not deleted
    assert ("old-search" in branches(shop)) is not deleted
    if deleted:
        assert "Remote branch origin/old-search deleted." in result.stdout
        assert "Branch old-search deleted (stale)." in result.stdout
    else:
        assert "Branch old-search and its remote branch origin/old-search kept" in result.stdout


def test_a_stale_branch_with_unpushed_commits_is_never_offered(tmp_path: Path, shop: Path) -> None:
    origin, worktree = _stale_branch(shop, tmp_path)
    commit(worktree, "local-search.txt", "local search only")

    result = _run(
        tmp_path, ["worktree", "rm", str(worktree), "--force"], answer="y\ny\n", now=_later()
    )

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert _STALE_QUESTION not in result.stdout
    assert "Branch old-search kept: it has commits on no remote branch." in result.stdout
    assert "old-search" in branches(origin)
    assert "old-search" in branches(shop)


def test_a_stale_branch_whose_unpushed_commits_git_cannot_read_is_never_offered(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, worktree = _stale_branch(shop, tmp_path)
    monkeypatch.setattr(worktree_git, "unpushed_counts", lambda *arguments: None)

    result = _run(
        tmp_path, ["worktree", "rm", str(worktree), "--force"], answer="y\ny\n", now=_later()
    )

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert _STALE_QUESTION not in result.stdout
    assert (
        "Branch old-search kept: git could not tell whether its commits are pushed."
        in result.stdout
    )
    assert "old-search" in branches(origin)
    assert "old-search" in branches(shop)


def test_a_remote_branch_that_moved_since_it_was_shown_is_kept_with_the_local_branch(
    tmp_path: Path, shop: Path
) -> None:
    origin, worktree = _stale_branch(shop, tmp_path)
    plan = plan_removal(worktree, [], verdict_settings=VerdictSettings(now=_later()))
    assert plan is not None
    assert plan.stale_remote is not None
    _moved_on_origin(origin, tmp_path)
    removed = execute_removal(plan, force=False)
    assert (removed.removed, removed.branch_message) == (True, None)

    outcome = delete_stale_branch(plan)

    assert (outcome.remote_deleted, outcome.branch_deleted) == (False, False)
    assert outcome.messages == [
        "Remote branch origin/old-search kept: it moved on the remote since it was checked.",
        "Branch old-search kept: its remote branch was not deleted.",
    ]
    assert "old-search" in branches(origin)
    assert "old-search" in branches(shop)


def _upstream_deleted_on_origin(shop: Path, tmp_path: Path) -> Path:
    # The branch's upstream is deleted on the bare origin; nothing here is pruned, so its
    # remote-tracking ref stays and git does not mark it gone.
    origin, worktree = _stale_branch(shop, tmp_path)
    git(origin, "branch", "-q", "-D", "old-search")
    return worktree


def test_ls_fetch_sees_an_upstream_deleted_on_its_remote_and_plain_ls_does_not(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _upstream_deleted_on_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]
    now = _later()

    plain = _listed(_run(tmp_path, ["worktree", "ls", "--json"], terminals=terminals, now=now))
    fetched = _listed(
        _run(tmp_path, ["worktree", "ls", "--json", "--fetch"], terminals=terminals, now=now)
    )

    assert (plain[worktree]["upstream_gone"], plain[worktree]["branch_verdict"]) == (
        False,
        "stale",
    )
    assert (fetched[worktree]["upstream_gone"], fetched[worktree]["branch_verdict"]) == (
        True,
        "open",
    )
    assert fetched[shop]["fetched"] is True
    # Nothing was pruned or written by the listing.
    assert git(shop, "rev-parse", "--verify", "-q", "refs/remotes/origin/old-search").strip()


@pytest.mark.parametrize(
    "options, offered", [([], False), (["--no-fetch"], True)], ids=["refreshed", "no-fetch"]
)
def test_rm_sees_an_upstream_deleted_on_its_remote_and_offers_no_remote_delete(
    tmp_path: Path, shop: Path, options: list[str], *, offered: bool
) -> None:
    worktree = _upstream_deleted_on_origin(shop, tmp_path)

    result = _run(
        tmp_path, ["worktree", "rm", str(worktree), *options], answer="y\nn\n", now=_later()
    )

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert (_STALE_QUESTION in result.stdout) is offered
    if not offered:
        assert "Branch old-search kept: it is not merged." in result.stdout
    assert "old-search" in branches(shop)


def _failing_ls_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A `git` first on PATH that fails every ls-remote and hands every other call to git.
    folder = tmp_path / "stand-in-bin"
    folder.mkdir()
    script = folder / "git"
    script.write_text(
        "#!/bin/sh\n"
        'for argument in "$@"; do\n'
        '  if [ "$argument" = ls-remote ]; then\n'
        '    echo "fatal: Could not read from remote repository." >&2\n'
        "    exit 128\n"
        "  fi\n"
        "done\n"
        f'exec "{_REAL_GIT}" "$@"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def test_a_failed_ls_remote_has_its_own_line_and_does_not_fail_the_fetch(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _upstream_deleted_on_origin(shop, tmp_path)
    _failing_ls_remote(tmp_path, monkeypatch)
    terminals = [make_terminal("t1", cwd=shop)]

    listed = _listed(_run(tmp_path, ["worktree", "ls", "--json", "--fetch"], terminals=terminals))
    # A failed listing does not make the repository fresh: the next run lists it again.
    table = _run(tmp_path, ["worktree", "ls", "--fetch"], terminals=terminals)

    assert (listed[shop]["fetched"], listed[shop]["fetch_error"]) == (True, None)
    # git's own [gone] marker decides, as without a fetch.
    assert listed[worktree]["upstream_gone"] is False
    assert table.exit_code == 0, table.output
    assert "fetch failed" not in table.stdout
    assert (
        "acme-shop: could not list branches on origin: Could not read from remote repository.;"
        " gone branches may show as present"
    ) in table.stdout.splitlines()


def test_a_failed_ls_remote_in_rm_has_its_own_line_and_the_removal_goes_on(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _upstream_deleted_on_origin(shop, tmp_path)
    _failing_ls_remote(tmp_path, monkeypatch)

    result = _run(tmp_path, ["worktree", "rm", str(worktree), "--yes"])

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert result.stderr.splitlines() == [
        "acme-shop: could not list branches on origin: Could not read from remote repository.;"
        " gone branches may show as present"
    ]


def test_a_skipped_recent_repository_keeps_the_listing_so_verdicts_do_not_flip(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _upstream_deleted_on_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]
    now = _later()
    arguments = ["worktree", "ls", "--json", "--fetch"]

    first = _listed(_run(tmp_path, arguments, terminals=terminals, now=now))
    second = _listed(_run(tmp_path, arguments, terminals=terminals, now=now + timedelta(minutes=1)))

    assert (first[shop]["fetched"], second[shop]["fetched"], second[shop]["fetch_skipped"]) == (
        True,
        None,
        "recent",
    )
    for listed in (first, second):
        assert (listed[worktree]["upstream_gone"], listed[worktree]["branch_verdict"]) == (
            True,
            "open",
        )
    recorded = json.loads((tmp_path / "fetches.json").read_text())
    assert set(recorded["listed"][str(shop / ".git")]) == {"origin"}


def test_a_remote_branch_that_moved_since_the_fetch_is_not_stale(
    tmp_path: Path, shop: Path
) -> None:
    origin, worktree = _stale_branch(shop, tmp_path)
    _moved_on_origin(origin, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]
    now = _later()

    plain = _listed(_run(tmp_path, ["worktree", "ls", "--json"], terminals=terminals, now=now))
    fetched = _listed(
        _run(tmp_path, ["worktree", "ls", "--json", "--fetch"], terminals=terminals, now=now)
    )

    assert plain[worktree]["branch_verdict"] == "stale"
    assert (fetched[worktree]["branch_verdict"], fetched[worktree]["upstream_gone"]) == (
        "open",
        False,
    )


@pytest.mark.parametrize("listing_agrees", [True, False], ids=["agrees", "moved"])
def test_rm_leases_on_the_listed_commit_and_never_offers_a_moved_remote_branch(
    tmp_path: Path, shop: Path, *, listing_agrees: bool
) -> None:
    _origin, worktree = _stale_branch(shop, tmp_path)
    tracked = git(shop, "rev-parse", "origin/old-search").strip()
    listed = tracked if listing_agrees else git(shop, "rev-parse", "main").strip()

    plan = plan_removal(
        worktree,
        [],
        verdict_settings=VerdictSettings(now=_later()),
        remote_heads={"origin": {"main": listed, "old-search": listed}},
    )

    assert plan is not None
    if listing_agrees:
        assert plan.stale_remote is not None
        assert plan.stale_remote.commit == listed
    else:
        assert plan.stale_remote is None
        assert plan.worktree.branch_verdict == "open"
