from __future__ import annotations

import json
import re
import shutil
import time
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

from herdrmap.core.errors import HostError
from herdrmap.core.models import Settings, Terminal, TerminalState
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import cli as worktree_cli
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees import removal
from herdrmap.plugins.worktrees.models import RemovalOutcome, RemovalPlan
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.removal import execute_removal, plan_removal
from herdrmap.plugins.worktrees.render import size_text
from herdrmap.plugins.worktrees.sizes import disk_usage_kib


def _app(terminals: list[Terminal], tmp_path: Path, roots: list[Path] | None = None) -> typer.Typer:
    host = FakeTerminalHost(terminals=terminals)
    plugin = WorktreePlugin(
        Settings(worktree_roots=roots or []), size_cache_path=tmp_path / "sizes.json"
    )
    return create_app(
        hosts={"fake": lambda: host, "broken": lambda: FakeTerminalHost(error=HostError("down"))},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )


def _rm(
    tmp_path: Path, path: Path, *options: str, terminals: list[Terminal], answer: str = ""
) -> Result:
    return CliRunner().invoke(
        _app(terminals, tmp_path), ["worktree", "rm", str(path), *options], input=answer
    )


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


def _merged_worktree(shop: Path) -> Path:
    worktree = add_worktree(shop, "acme-shop-merged", "merged-work")
    commit(worktree, "merged.txt", "merged work")
    git(shop, "merge", "-q", "--ff-only", "merged-work")
    return worktree


def _unmerged_worktree(shop: Path) -> Path:
    worktree = add_worktree(shop, "acme-shop-unmerged", "unmerged-work")
    commit(worktree, "unmerged.txt", "unmerged work")
    return worktree


def test_a_declined_prompt_removes_nothing(tmp_path: Path, shop: Path) -> None:
    worktree = _merged_worktree(shop)

    result = _rm(tmp_path, worktree, terminals=[], answer="n\n")

    assert result.exit_code == 9
    assert "Branch merged-work will also be deleted" in result.stdout
    assert "Nothing removed." in result.stdout
    assert worktree.is_dir()
    assert "merged-work" in branches(shop)


def test_a_merged_clean_worktree_is_removed_and_its_branch_deleted_with_d(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _merged_worktree(shop)

    result = _rm(tmp_path, worktree, terminals=[], answer="y\n")

    assert result.exit_code == 0, result.output
    assert "Worktree removed." in result.stdout
    assert "Branch merged-work deleted (merged)." in result.stdout
    assert not worktree.exists()
    assert branches(shop) == ["main"]


def _pushed_then_committed(shop: Path, tmp_path: Path) -> Path:
    # A branch pushed to origin, then one more commit that is not.
    add_origin(shop, tmp_path)
    worktree = add_worktree(shop, "acme-shop-pushed", "pushed-work")
    commit(worktree, "pushed.txt", "pushed work")
    git(worktree, "push", "-q", "-u", "origin", "pushed-work")
    commit(worktree, "local.txt", "local only work")
    return worktree


@pytest.mark.parametrize(
    "make_unsafe, reason",
    [
        ("uncommitted", "keep: uncommitted"),
        ("unpushed", "keep: unpushed"),
        ("unpushed-after-a-push", "keep: unpushed"),
    ],
)
def test_uncommitted_or_unpushed_work_is_refused_without_force(
    tmp_path: Path, shop: Path, make_unsafe: str, reason: str
) -> None:
    if make_unsafe == "uncommitted":
        worktree = _merged_worktree(shop)
        (worktree / "draft.txt").write_text("draft\n")
    elif make_unsafe == "unpushed":
        worktree = _unmerged_worktree(shop)
    else:
        worktree = _pushed_then_committed(shop, tmp_path)

    result = _rm(tmp_path, worktree, "--no-fetch", terminals=[], answer="y\n")

    assert result.exit_code == 7
    assert reason in result.stderr
    assert "--force" in result.stderr
    assert worktree.is_dir()


def test_force_on_a_dirty_worktree_still_shows_the_loss_and_asks(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _merged_worktree(shop)
    (worktree / "draft.txt").write_text("draft\n")

    declined = _rm(tmp_path, worktree, "--force", terminals=[], answer="n\n")
    accepted = _rm(tmp_path, worktree, "--force", terminals=[], answer="y\n")

    assert declined.exit_code == 9
    assert "Uncommitted files: 1" in declined.stdout
    assert "?? draft.txt" in declined.stdout
    assert accepted.exit_code == 0, accepted.output
    assert not worktree.exists()


def test_an_unmerged_branch_is_kept_after_a_forced_removal(tmp_path: Path, shop: Path) -> None:
    worktree = _unmerged_worktree(shop)

    result = _rm(tmp_path, worktree, "--force", "--yes", terminals=[])

    assert result.exit_code == 0, result.output
    assert "Commits not on main: 1" in result.stdout
    assert "Unpushed commits: 1" in result.stdout
    assert "unmerged work" in result.stdout
    assert "Branch unmerged-work kept: it is not merged." in result.stdout
    assert not worktree.exists()
    assert "unmerged-work" in branches(shop)


@pytest.mark.parametrize("options", [[], ["--force", "--yes"]], ids=["plain", "forced"])
def test_a_live_session_inside_always_blocks_removal(
    tmp_path: Path, shop: Path, options: list[str]
) -> None:
    worktree = _merged_worktree(shop)
    (worktree / "src").mkdir()
    terminals = [make_terminal("t48", name="stream-checkout", cwd=worktree / "src")]

    result = _rm(tmp_path, worktree, *options, terminals=terminals, answer="y\n")

    assert result.exit_code == 8
    assert "t48 (stream-checkout)" in result.stderr
    assert worktree.is_dir()


def test_a_gone_session_does_not_block_removal(tmp_path: Path, shop: Path) -> None:
    worktree = _merged_worktree(shop)
    terminals = [make_terminal("t48", cwd=worktree, state=TerminalState.FINISHED)]

    result = _rm(tmp_path, worktree, "--yes", terminals=terminals)

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("options", [[], ["--force", "--yes"]], ids=["plain", "forced"])
def test_the_main_worktree_is_never_removed(tmp_path: Path, shop: Path, options: list[str]) -> None:
    result = _rm(tmp_path, shop, *options, terminals=[], answer="y\n")

    assert result.exit_code == 8
    assert "main worktree" in result.stderr
    assert (shop / "README.md").exists()


def test_a_folder_that_is_not_a_worktree_is_not_found(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    result = _rm(tmp_path, plain, terminals=[])

    assert result.exit_code == 4


def test_removal_is_refused_when_the_host_cannot_be_read(tmp_path: Path, shop: Path) -> None:
    worktree = _merged_worktree(shop)

    result = CliRunner().invoke(
        _app([], tmp_path), ["--host", "broken", "worktree", "rm", str(worktree), "--yes"]
    )

    assert result.exit_code == 3
    assert worktree.is_dir()


def test_ls_lists_and_filters_orphans_as_text_and_json(tmp_path: Path, shop: Path) -> None:
    merged = _merged_worktree(shop)
    unmerged = _unmerged_worktree(shop)
    app = _app([make_terminal("t1", name="acme-lead", cwd=shop)], tmp_path)

    table = CliRunner().invoke(app, ["worktree", "ls"])
    orphans = CliRunner().invoke(app, ["worktree", "ls", "--orphans", "--json"])

    assert table.exit_code == 0
    lines = table.stdout.splitlines()
    assert lines[0].split() == [
        "REPO",
        "BRANCH",
        "OWNER",
        "DIRTY",
        "UNPUSHED",
        "VS",
        "TRUNK",
        "LAST",
        "COMMIT",
        "FOLDER",
        "STATE",
        "PATH",
    ]
    assert lines[1].split()[:7] == ["acme-shop", "main", "t1", "live", "0", "0", "-"]
    assert lines[1].endswith(f"{shop} (main folder)")
    document = json.loads(orphans.stdout)
    assert document["version"] == 1
    assert [worktree["path"] for worktree in document["worktrees"]] == [str(merged)]
    assert str(unmerged) not in orphans.stdout


def test_ls_size_measures_into_the_cache(tmp_path: Path, shop: Path) -> None:
    result = CliRunner().invoke(
        _app([make_terminal("t1", cwd=shop)], tmp_path), ["worktree", "ls", "--size", "--json"]
    )

    [worktree] = json.loads(result.stdout)["worktrees"]
    assert isinstance(worktree["size_kib"], int)
    assert str(shop) in json.loads((tmp_path / "sizes.json").read_text())


def test_the_default_branch_is_never_deleted_with_its_worktree(tmp_path: Path, shop: Path) -> None:
    git(shop, "checkout", "-q", "-b", "trunk-work")
    on_main = (tmp_path / "acme-shop-main").resolve()
    git(shop, "worktree", "add", "-q", str(on_main), "main")

    result = _rm(tmp_path, on_main, "--yes", terminals=[])

    assert result.exit_code == 0, result.output
    assert "Branch main will be kept (it is the default branch)." in result.stdout
    assert "Branch main kept: it is the default branch." in result.stdout
    assert "main" in branches(shop)


@pytest.mark.parametrize("failing", ["uncommitted_files", "commits_ahead"])
def test_what_git_cannot_read_is_unknown_and_refused_without_force(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    worktree = _unmerged_worktree(shop) if failing == "commits_ahead" else _merged_worktree(shop)
    monkeypatch.setattr(worktree_git, failing, lambda *arguments: None)

    result = _rm(tmp_path, worktree, terminals=[], answer="y\n")

    assert result.exit_code == 7
    assert "unknown (git could not read them)" in result.stdout
    assert worktree.is_dir()


def test_a_worktree_already_gone_from_disk_points_at_git_worktree_prune(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _merged_worktree(shop)
    shutil.rmtree(worktree)

    result = _rm(tmp_path, worktree, "--force", "--yes", terminals=[make_terminal("t1", cwd=shop)])

    assert result.exit_code == 11
    assert "already gone from disk" in result.stderr
    assert "git worktree prune" in result.stderr
    assert str(worktree) in git(shop, "worktree", "list", "--porcelain")


def test_a_failure_message_never_sends_control_characters(tmp_path: Path) -> None:
    plain = tmp_path / "plain\x1b[2J"
    plain.mkdir()

    result = _rm(tmp_path, plain, terminals=[])

    assert result.exit_code == 4
    assert "\x1b" not in result.stderr
    assert "plain\\x1b[2J" in result.stderr


@pytest.mark.parametrize("removed", [True, False], ids=["removed", "git-failed"])
def test_gits_removal_messages_never_send_control_characters(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch, *, removed: bool
) -> None:
    worktree = _merged_worktree(shop)

    def removal_with_hostile_messages(
        plan: RemovalPlan, *, force: bool, delete_precious: bool = False
    ) -> RemovalOutcome:
        return RemovalOutcome(
            removed=removed,
            message="fatal: \x1b[31mred\nsecond line",
            branch_deleted=removed,
            branch_message="Deleted branch \x1b]0;title\x07" if removed else None,
        )

    monkeypatch.setattr(worktree_cli, "execute_removal", removal_with_hostile_messages)

    result = _rm(tmp_path, worktree, "--yes", terminals=[])

    assert "\x1b" not in result.output
    assert "\x07" not in result.output
    assert "fatal: \\x1b[31mred\\nsecond line" in result.output
    if removed:
        assert "Deleted branch \\x1b]0;title\\x07" in result.stdout


def test_a_pushed_but_unmerged_clean_folder_is_removed_without_force_and_its_branch_kept(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    worktree = add_worktree(shop, "acme-shop-pushed", "pushed-work")
    commit(worktree, "pushed.txt", "pushed work")
    git(worktree, "push", "-q", "-u", "origin", "pushed-work")

    result = _rm(tmp_path, worktree, terminals=[], answer="y\n")

    assert result.exit_code == 0, result.output
    assert "Unpushed commits: 0" in result.stdout
    assert "Branch pushed-work kept: it is not merged." in result.stdout
    assert not worktree.exists()
    assert "pushed-work" in branches(shop)


def test_a_branch_done_by_squash_with_its_remote_branch_deleted_is_removed_with_its_branch(
    tmp_path: Path, shop: Path
) -> None:
    origin = add_origin(shop, tmp_path)
    worktree = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(worktree, "checkout-one.txt", "checkout one")
    commit(worktree, "checkout-two.txt", "checkout two")
    git(worktree, "push", "-q", "-u", "origin", "checkout")
    squash_merge(shop, "checkout", "checkout (squashed)")
    git(shop, "push", "-q", "origin", "main")
    git(origin, "branch", "-q", "-D", "checkout")
    git(shop, "branch", "-q", "-d", "-r", "origin/checkout")

    result = _rm(tmp_path, worktree, terminals=[], answer="y\n")

    assert result.exit_code == 0, result.output
    assert "Unpushed commits: 0" in result.stdout
    assert "Branch checkout deleted (merged by squash)." in result.stdout
    assert not worktree.exists()
    assert "checkout" not in branches(shop)


def _with_ignored(shop: Path, ignored: dict[str, str]) -> Path:
    # A merged, clean worktree holding `ignored` (path: content), all of them git-ignored.
    git_ignore = "".join(f"{path.split('/')[0]}\n" for path in ignored)
    commit(shop, ".gitignore", git_ignore.rstrip("\n"))
    worktree = _merged_worktree(shop)
    for path, content in ignored.items():
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_text(content)
    return worktree


@pytest.mark.parametrize(
    "answer, exit_code, removed",
    [("y\nn\n", 9, False), ("y\ny\n", 0, True)],
    ids=["declined", "agreed"],
)
def test_precious_ignored_files_get_their_own_question(
    tmp_path: Path, shop: Path, answer: str, exit_code: int, *, removed: bool
) -> None:
    worktree = _with_ignored(shop, {".env": "TOKEN=made-up\n"})

    result = _rm(tmp_path, worktree, terminals=[], answer=answer)

    assert result.exit_code == exit_code, result.output
    assert "Precious ignored files: 1" in result.stdout
    assert "git worktree remove deletes these precious ignored files" in result.stdout
    assert "Delete these too?" in result.stdout
    assert ("Nothing removed." in result.stdout) is not removed
    assert worktree.exists() is not removed
    assert (worktree / ".env").exists() is not removed


@pytest.mark.parametrize(
    "options, exit_code, removed",
    [(["--yes"], 7, False), (["--force", "--yes"], 0, True)],
    ids=["yes-stops", "force-yes-removes"],
)
def test_yes_alone_never_agrees_to_deleting_precious_files(
    tmp_path: Path, shop: Path, options: list[str], exit_code: int, *, removed: bool
) -> None:
    worktree = _with_ignored(shop, {".env": "TOKEN=made-up\n"})

    result = _rm(tmp_path, worktree, *options, terminals=[])

    assert result.exit_code == exit_code, result.output
    assert "Delete these too?" not in result.stdout
    assert ("--yes does not agree" in result.stderr) is not removed
    assert worktree.exists() is not removed


def test_force_without_yes_still_asks_about_precious_files(tmp_path: Path, shop: Path) -> None:
    worktree = _with_ignored(shop, {".env": "TOKEN=made-up\n"})

    result = _rm(tmp_path, worktree, "--force", terminals=[], answer="y\nn\n")

    assert result.exit_code == 9
    assert "Delete these too?" in result.stdout
    assert (worktree / ".env").exists()


def test_rebuildable_ignored_folders_are_named_and_never_asked_about(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _with_ignored(
        shop, {".venv/bin/python": "made-up\n", "node_modules/left-pad/index.js": "made-up\n"}
    )

    result = _rm(tmp_path, worktree, terminals=[], answer="y\n")

    assert result.exit_code == 0, result.output
    assert "Rebuildable ignored files: .venv/, node_modules/" in result.stdout
    assert "Precious ignored files" not in result.stdout
    assert "Delete these too?" not in result.stdout
    assert not worktree.exists()


def test_precious_files_are_shown_with_their_sizes(tmp_path: Path, shop: Path) -> None:
    worktree = _with_ignored(shop, {".env": "TOKEN=made-up\n", "data/orders.db": "x" * 200_000})
    outside = tmp_path / "big-outside.bin"
    outside.write_bytes(b"x" * 4_000_000)
    (worktree / "data" / "linked.bin").symlink_to(outside)

    result = _rm(tmp_path, worktree, terminals=[], answer="n\n")

    assert result.exit_code == 9
    sizes = {
        match.group(2): int(match.group(1))
        for match in re.finditer(r"^ +(\d+)K  (\S+)$", result.stdout, re.MULTILINE)
    }
    assert set(sizes) == {".env", "data/"}
    # data/ holds about 200K and a link to 4M outside it, which is not followed.
    assert 190 <= sizes["data/"] < 1024


def test_a_walk_past_its_deadline_is_unknown(tmp_path: Path) -> None:
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "orders.db").write_text("made-up\n")

    assert disk_usage_kib(folder, time.monotonic() - 1) is None
    assert disk_usage_kib(folder, time.monotonic() + 60) is not None


@pytest.mark.parametrize(
    "size_kib, shown",
    [(None, "?"), (0, "0K"), (1023, "1023K"), (1536, "1.5M"), (3 * 1024 * 1024, "3.0G")],
)
def test_sizes_are_shown_in_k_m_and_g(size_kib: int | None, shown: str) -> None:
    assert size_text(size_kib) == shown


@pytest.mark.parametrize(
    "options, answer, exit_code, removed",
    [
        ([], "y\n", 7, False),
        (["--force"], "y\nn\n", 9, False),
        (["--force"], "y\ny\n", 0, True),
        (["--yes"], "", 7, False),
        (["--force", "--yes"], "", 0, True),
    ],
    ids=["plain", "force-declined", "force-agreed", "yes-stops", "force-yes"],
)
def test_unreadable_ignored_files_are_asked_about_like_precious_ones(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    answer: str,
    exit_code: int,
    *,
    removed: bool,
) -> None:
    worktree = _merged_worktree(shop)
    monkeypatch.setattr(worktree_git, "ignored_paths", lambda *arguments: None)

    result = _rm(tmp_path, worktree, *options, terminals=[], answer=answer)

    assert result.exit_code == exit_code, result.output
    assert "Ignored files: unknown (git could not read them)" in result.stdout
    asked = "Could not read this folder's ignored files" in result.stdout
    assert asked is (options == ["--force"])
    assert worktree.exists() is not removed


def test_execute_removal_refuses_unreadable_ignored_files_without_agreement(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _merged_worktree(shop)
    monkeypatch.setattr(worktree_git, "ignored_paths", lambda *arguments: None)
    plan = plan_removal(worktree, [])
    assert plan is not None

    with pytest.raises(ValueError, match="ignored files"):
        execute_removal(plan, force=True)

    assert worktree.is_dir()


def test_only_the_plan_rm_acts_on_lists_and_measures_ignored_files(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_origin(shop, tmp_path)
    worktree = _with_ignored(shop, {".env": "TOKEN=made-up\n"})
    reads: list[str] = []
    real_ignored_paths = worktree_git.ignored_paths
    real_measure_within = removal.measure_within

    def counted_ignored_paths(path: Path) -> list[str] | None:
        reads.append("listed")
        return real_ignored_paths(path)

    def counted_measure_within(paths: list[Path]) -> dict[Path, int | None]:
        reads.append("measured")
        return real_measure_within(paths)

    monkeypatch.setattr(worktree_git, "ignored_paths", counted_ignored_paths)
    monkeypatch.setattr(removal, "measure_within", counted_measure_within)

    result = _rm(tmp_path, worktree, terminals=[], answer="n\n")

    assert result.exit_code == 9, result.output
    assert "Precious ignored files: 1" in result.stdout
    assert reads == ["listed", "measured"]


def test_a_folder_in_use_does_not_claim_its_unpushed_commits_are_unreadable(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _merged_worktree(shop)
    terminals = [make_terminal("t48", name="stream-checkout", cwd=worktree)]

    result = _rm(tmp_path, worktree, terminals=terminals)

    assert result.exit_code == 8
    assert "Unpushed commits: not checked (in use)" in result.stdout
    assert "could not read" not in result.stdout
