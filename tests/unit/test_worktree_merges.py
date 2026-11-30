from __future__ import annotations

import json
import logging
import os
import shutil
import time
from datetime import UTC, datetime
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
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees import squash
from herdrmap.plugins.worktrees.cache_files import write_json_atomically
from herdrmap.plugins.worktrees.inventory import inventory
from herdrmap.plugins.worktrees.models import MergedBy, Worktree
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.render import worktree_table
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.utils import logging as herdrmap_logging

_DAY_SECONDS = 86400
# What a fetch leaves in FETCH_HEAD; an empty one is a fetch that failed.
_FETCH_HEAD_LINE = "0123456789abcdef0123456789abcdef01234567\t\tbranch 'main' of /home/dev/origin\n"


def _by_path(worktrees: list[Worktree]) -> dict[Path, Worktree]:
    return {worktree.path: worktree for worktree in worktrees}


def _app(
    terminals: list[Terminal], tmp_path: Path, settings: Settings | None = None
) -> typer.Typer:
    host = FakeTerminalHost(terminals=terminals)
    plugin = WorktreePlugin(
        settings or Settings(),
        size_cache_path=tmp_path / "sizes.json",
        patch_id_cache_path=tmp_path / "patch_ids.json",
    )
    return create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )


def _ls(tmp_path: Path, terminals: list[Terminal], *options: str, **settings: object) -> Result:
    app = _app(terminals, tmp_path, Settings.model_validate(settings) if settings else None)
    return CliRunner().invoke(app, ["worktree", "ls", *options])


def _listed(result: Result) -> dict[Path, dict[str, object]]:
    assert result.exit_code == 0, result.output
    return {Path(worktree["path"]): worktree for worktree in json.loads(result.stdout)["worktrees"]}


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


def _feature(shop: Path, name: str = "checkout") -> Path:
    worktree = add_worktree(shop, f"acme-shop-{name}", name)
    commit(worktree, f"{name}-one.txt", f"{name} one")
    commit(worktree, f"{name}-two.txt", f"{name} two")
    return worktree


def _merge_state(shop: Path, worktree: Path) -> tuple[bool | None, MergedBy | None]:
    listed = _by_path(inventory([make_terminal("t1", cwd=shop)], []))[worktree]
    return listed.merged, listed.merged_by


def _squash(shop: Path, worktree: Path) -> None:
    squash_merge(shop, worktree.name.removeprefix("acme-shop-"), "checkout (squashed)")


def _squash_with_an_extra_edit(shop: Path, worktree: Path) -> None:
    git(shop, "merge", "-q", "--squash", "checkout")
    (shop / "checkout-two.txt").write_text("edited while merging\n")
    git(shop, "add", "checkout-two.txt")
    git(shop, "commit", "-q", "-m", "checkout (squashed, edited)")


def _squash_after_other_work(shop: Path, worktree: Path) -> None:
    commit(shop, "pricing.txt", "pricing")
    _squash(shop, worktree)
    commit(shop, "search.txt", "search")


def _rebase_merge(shop: Path, worktree: Path) -> None:
    commit(shop, "pricing.txt", "pricing")
    for message in ("checkout one", "checkout two"):
        commit_id = git(worktree, "log", "--format=%H", "--grep", message).strip()
        git(shop, "cherry-pick", commit_id)


def _rebase_merge_of_one_commit(shop: Path, worktree: Path) -> None:
    commit(shop, "pricing.txt", "pricing")
    commit_id = git(worktree, "log", "--format=%H", "--grep", "checkout one").strip()
    git(shop, "cherry-pick", commit_id)


def _not_merged(shop: Path, worktree: Path) -> None:
    commit(shop, "pricing.txt", "pricing")


@pytest.mark.parametrize(
    "merge, expected",
    [
        (_squash, (True, MergedBy.SQUASH)),
        (_squash_after_other_work, (True, MergedBy.SQUASH)),
        (_squash_with_an_extra_edit, (False, None)),
        (_rebase_merge, (True, MergedBy.REBASE)),
        (_rebase_merge_of_one_commit, (False, None)),
        (_not_merged, (False, None)),
    ],
    ids=[
        "squash",
        "squash-between-other-commits",
        "squash-with-an-extra-edit",
        "rebase-merge",
        "only-part-rebased",
        "not-merged",
    ],
)
def test_a_branch_whose_change_is_on_main_counts_as_merged_only_on_an_exact_match(
    shop: Path, merge: object, expected: tuple[bool | None, MergedBy | None]
) -> None:
    worktree = _feature(shop)
    assert callable(merge)
    merge(shop, worktree)

    assert _merge_state(shop, worktree) == expected


def test_a_branch_that_changes_nothing_since_its_merge_base_is_merged(shop: Path) -> None:
    worktree = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(worktree, "checkout.txt", "checkout")
    git(worktree, "rm", "-q", "checkout.txt")
    git(worktree, "commit", "-q", "-m", "undo checkout")
    commit(shop, "pricing.txt", "pricing")

    listed = _by_path(inventory([make_terminal("t1", cwd=shop)], []))[worktree]

    assert (listed.merged, listed.merged_by, listed.ahead) == (True, MergedBy.NO_CHANGES, 2)
    assert listed.orphan is True


def test_a_branch_with_an_unrelated_history_is_not_merged(shop: Path) -> None:
    git(shop, "checkout", "-q", "--orphan", "fresh-start")
    commit(shop, "fresh.txt", "fresh start")
    git(shop, "checkout", "-q", "main")
    worktree = (shop.parent / "acme-shop-fresh").resolve()
    git(shop, "worktree", "add", "-q", str(worktree), "fresh-start")

    assert _merge_state(shop, worktree) == (False, None)


@pytest.mark.parametrize("failing", ["diff_patch_id", "commit_patch_ids", "merge_base"])
def test_a_squash_check_git_cannot_answer_is_unknown(
    shop: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    worktree = _feature(shop)
    _not_merged(shop, worktree)
    monkeypatch.setattr(worktree_git, failing, lambda *arguments: None)

    listed = _by_path(inventory([make_terminal("t1", cwd=shop)], []))[worktree]

    assert (listed.merged, listed.merged_by, listed.orphan) == (None, None, False)


def test_more_base_commits_than_the_limit_make_the_squash_check_unknown(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _feature(shop)
    commit(shop, "pricing.txt", "pricing")
    _squash(shop, worktree)
    monkeypatch.setattr(squash, "SQUASH_SCAN_COMMIT_LIMIT", 1)

    assert _merge_state(shop, worktree) == (None, None)


def test_patch_ids_are_kept_in_the_cache_file_for_the_next_run(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _feature(shop)
    _squash_after_other_work(shop, worktree)
    cache_file = tmp_path / "cache" / "patch_ids.json"
    reads: list[str] = []
    for name in ("diff_patch_id", "commit_patch_ids"):
        real = getattr(worktree_git, name)

        def counting(*arguments: object, real: object = real, name: str = name) -> object:
            reads.append(name)
            assert callable(real)
            return real(*arguments)

        monkeypatch.setattr(worktree_git, name, counting)
    terminals = [make_terminal("t1", cwd=shop)]

    first = inventory(terminals, [], patch_ids=PatchIdCache(cache_file))
    reads_on_the_first_run = len(reads)
    second = inventory(terminals, [], patch_ids=PatchIdCache(cache_file))

    assert _by_path(first)[worktree].merged_by is MergedBy.SQUASH
    assert _by_path(second)[worktree].merged_by is MergedBy.SQUASH
    assert reads_on_the_first_run > 0
    assert len(reads) == reads_on_the_first_run
    assert json.loads(cache_file.read_text())["version"] == 2


def test_a_squashed_worktree_is_shown_as_squashed_in_aligned_columns(shop: Path) -> None:
    worktree = _feature(shop)
    _squash(shop, worktree)
    unmerged = _feature(shop, "search")

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))
    lines = worktree_table(
        [worktrees[shop], worktrees[worktree], worktrees[unmerged]], now=datetime.now(tz=UTC)
    ).splitlines()

    state_column = lines[0].index("STATE")
    path_column = lines[0].index("PATH")
    assert [line[state_column:path_column].strip() for line in lines] == [
        "STATE",
        "open",
        "done (squash)",
        "open",
    ]
    assert {line.index(str(shop.parent)) for line in lines[1:]} == {path_column}


def _rm(tmp_path: Path, path: Path, *options: str, answer: str = "") -> Result:
    return CliRunner().invoke(
        _app([], tmp_path), ["worktree", "rm", str(path), *options], input=answer
    )


def test_a_squash_merged_worktree_is_removed_without_force_but_its_branch_is_kept(
    tmp_path: Path, shop: Path
) -> None:
    worktree = _feature(shop)
    _squash(shop, worktree)

    declined = _rm(tmp_path, worktree, answer="n\n")
    accepted = _rm(tmp_path, worktree, answer="y\n")

    assert declined.exit_code == 9
    assert "Merged:     merged (squashed) into main" in declined.stdout
    assert "Commits not on main: 2" in declined.stdout
    assert "Branch checkout will be kept (git does not see it as merged)." in declined.stdout
    assert accepted.exit_code == 0, accepted.output
    assert "Branch checkout kept: git does not see it as merged." in accepted.stdout
    assert not worktree.exists()
    assert "checkout" in branches(shop)


def _stale_local_main(shop: Path, tmp_path: Path) -> tuple[Path, Path]:
    # origin's main gets the merged work and one more commit; the local main stays behind.
    add_origin(shop, tmp_path)
    merged = _feature(shop, "merged")
    git(merged, "push", "-q", "origin", "merged:main")
    later = add_worktree(shop, "acme-shop-later", None)
    git(later, "checkout", "-q", "--detach", "origin/main")
    commit(later, "later.txt", "later work on origin")
    git(later, "push", "-q", "origin", "HEAD:main")
    git(shop, "fetch", "-q", "origin")
    git(later, "checkout", "-q", "-b", "on-origin", "origin/main")
    commit(later, "on-origin.txt", "work based on origin")
    return merged, later


def test_a_stale_local_main_is_not_the_comparison_base(tmp_path: Path, shop: Path) -> None:
    merged, later = _stale_local_main(shop, tmp_path)

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    assert git(shop, "rev-list", "--count", "main..origin/main").strip() == "3"
    assert (worktrees[merged].merged, worktrees[merged].merged_by) == (True, MergedBy.GIT)
    assert (worktrees[merged].ahead, worktrees[merged].compared_to) == (0, "origin/main")
    assert (worktrees[later].ahead, worktrees[later].merged) == (1, False)
    assert worktrees[shop].ahead == 0


def test_diverged_local_and_remote_main_count_a_merge_into_either(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    local_only = _feature(shop, "local-only")
    git(shop, "merge", "-q", "--ff-only", "local-only")
    remote_only = _feature(shop, "remote-only")
    git(remote_only, "push", "-q", "origin", "remote-only:main")
    neither = _feature(shop, "neither")

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    assert worktrees[local_only].merged is True
    assert worktrees[remote_only].merged is True
    assert (worktrees[neither].merged, worktrees[neither].ahead) == (False, 2)
    assert worktrees[neither].compared_to == "origin/main"


def test_the_local_main_s_upstream_remote_is_preferred_to_origin(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    git(shop, "remote", "add", "upstream", str(upstream))
    git(shop, "push", "-q", "upstream", "main")
    git(shop, "branch", "-q", "--set-upstream-to=upstream/main", "main")
    merged = _feature(shop, "merged")
    git(merged, "push", "-q", "upstream", "merged:main")
    git(shop, "fetch", "-q", "upstream")

    worktree = _by_path(inventory([make_terminal("t1", cwd=shop)], []))[merged]

    assert (worktree.compared_to, worktree.merged, worktree.ahead) == ("upstream/main", True, 0)


def _hint_lines(result: Result) -> list[str]:
    assert result.exit_code == 0, result.output
    _table, _separator, hints = result.stdout.partition("\n\n")
    return [line for line in hints.splitlines() if line]


_FRESHNESS_SUGGESTION = "(run herdrmap worktree ls --fetch)"


@pytest.mark.parametrize(
    "with_remote, fetched_seconds_ago, expected",
    [
        (
            True,
            10 * _DAY_SECONDS,
            f"acme-shop: last fetched 10d ago {_FRESHNESS_SUGGESTION}",
        ),
        (True, 3 * 3600, f"acme-shop: last fetched 3h ago {_FRESHNESS_SUGGESTION}"),
        (True, 10 * 60, None),
        (True, None, f"acme-shop: never checked against origin/main here {_FRESHNESS_SUGGESTION}"),
        (False, None, None),
    ],
    ids=["days", "hours", "fresh", "never-checked", "no-remote"],
)
def test_a_repository_not_checked_for_an_hour_gets_a_freshness_line(
    tmp_path: Path,
    shop: Path,
    with_remote: bool,
    fetched_seconds_ago: int | None,
    expected: str | None,
) -> None:
    if with_remote:
        add_origin(shop, tmp_path)
    fetch_head = shop / ".git" / "FETCH_HEAD"
    if fetched_seconds_ago is not None:
        fetch_head.write_text(_FETCH_HEAD_LINE)
        fetched_at = time.time() - fetched_seconds_ago - 60
        os.utime(fetch_head, (fetched_at, fetched_at))
    terminals = [make_terminal("t1", cwd=shop)]

    hints = _hint_lines(_ls(tmp_path, terminals, "--no-fetch"))
    [listed] = _listed(_ls(tmp_path, terminals, "--json", "--no-fetch")).values()

    assert hints == ([expected] if expected else [])
    if fetched_seconds_ago is None:
        assert listed["last_fetched"] is None
    else:
        assert isinstance(listed["last_fetched"], str)
        assert datetime.fromisoformat(listed["last_fetched"]).timestamp() == pytest.approx(
            fetch_head.stat().st_mtime
        )
    assert listed["has_remote"] is with_remote


def test_worktree_folders_that_are_gone_get_one_prune_line(tmp_path: Path, shop: Path) -> None:
    gone = [add_worktree(shop, f"acme-shop-{name}", name) for name in ("one", "two")]
    for folder in gone:
        shutil.rmtree(folder)

    hints = _hint_lines(_ls(tmp_path, [make_terminal("t1", cwd=shop)]))

    assert hints == [
        f"acme-shop: 2 folders gone (acme-shop-one, acme-shop-two); "
        f"run: git -C {shop} worktree prune"
    ]
    assert str(shop) in git(shop, "worktree", "list", "--porcelain")


def _app_worktree(tmp_path: Path, app_folder: Path) -> tuple[Path, Path]:
    # A repository no session or root points at, with a worktree in the app's layout
    # <folder>/<repo>/<branch> (a branch with a slash nests one folder deeper).
    shop = make_repository(tmp_path / "elsewhere")
    worktree = app_folder / "acme-shop" / "stream" / "checkout"
    worktree.parent.mkdir(parents=True)
    git(shop, "worktree", "add", "-q", "-b", "stream/checkout", str(worktree))
    return shop, worktree.resolve()


def _write_app_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    app_home = tmp_path / "app-home"
    app_home.mkdir()
    (app_home / "settings.json").write_text(text)
    monkeypatch.setenv("HERDR_APP_HOME", str(app_home))


@pytest.mark.parametrize(
    "settings_text, use_default_folder",
    [
        (None, True),
        ('{"worktrees": {"directory": "{folder}"}}', False),
        ('{"worktrees.directory": "{folder}"}', False),
        ('{"theme": "dark"}', True),
    ],
    ids=["no-settings-file", "nested-key", "flat-key", "no-folder-set"],
)
def test_the_app_worktree_folder_adds_its_repositories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings_text: str | None,
    use_default_folder: bool,
) -> None:
    app_folder = (
        Path.home() / ".herdr" / "worktrees" if use_default_folder else tmp_path / "app-worktrees"
    )
    if settings_text is not None:
        _write_app_settings(
            tmp_path, monkeypatch, settings_text.replace("{folder}", str(app_folder))
        )
    shop, worktree = _app_worktree(tmp_path, app_folder)

    listed = _listed(_ls(tmp_path, [], "--json"))

    assert set(listed) == {shop, worktree}
    assert listed[worktree]["branch"] == "stream/checkout"


@pytest.mark.parametrize(
    "settings, found",
    [
        ({"scan_app_worktree_folder": False}, False),
        ({"app_worktree_folder": "{folder}"}, True),
    ],
    ids=["turned-off", "overridden"],
)
def test_herdrmap_config_turns_off_or_overrides_the_app_worktree_folder(
    tmp_path: Path, settings: dict[str, object], found: bool
) -> None:
    app_folder = tmp_path / "app-worktrees"
    _shop, worktree = _app_worktree(
        tmp_path, Path.home() / ".herdr" / "worktrees" if not found else app_folder
    )
    configured = {
        key: value.replace("{folder}", str(app_folder)) if isinstance(value, str) else value
        for key, value in settings.items()
    }

    listed = _listed(_ls(tmp_path, [], "--json", **configured))

    assert (worktree in listed) is found


def test_a_malformed_app_settings_file_warns_once_and_uses_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_app_settings(tmp_path, monkeypatch, "{not json")
    _shop, worktree = _app_worktree(tmp_path, Path.home() / ".herdr" / "worktrees")
    app_logger = herdrmap_logging.initialise_logger("herdrmap.data.app_worktrees")
    app_logger.addHandler(caplog.handler)
    try:
        listed = _listed(_ls(tmp_path, [], "--json"))
    finally:
        app_logger.removeHandler(caplog.handler)

    assert worktree in listed
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "not valid" in warnings[0].getMessage()


def _unrelated_remote(tmp_path: Path, shop: Path) -> str:
    # A bare "frontend" repository holding an unrelated project, fetched into the shop.
    frontend_work = tmp_path / "acme-frontend"
    frontend_work.mkdir()
    git(frontend_work, "init", "-q", "-b", "main")
    git(frontend_work, "config", "user.name", "Dev")
    git(frontend_work, "config", "user.email", "dev@example.com")
    commit(frontend_work, "app.js", "frontend start")
    frontend = tmp_path / "frontend.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(frontend))
    git(frontend_work, "push", "-q", str(frontend), "main")
    git(shop, "remote", "add", "frontend", str(frontend))
    git(shop, "fetch", "-q", "frontend")
    return "frontend/main"


@pytest.mark.parametrize(
    "local_main_tracks_the_unrelated_project", [False, True], ids=["upstream", "local-main"]
)
def test_an_unrelated_upstream_remote_is_never_the_comparison_base(
    tmp_path: Path, shop: Path, local_main_tracks_the_unrelated_project: bool
) -> None:
    add_origin(shop, tmp_path)
    unrelated = _unrelated_remote(tmp_path, shop)
    if local_main_tracks_the_unrelated_project:
        git(shop, "checkout", "-q", "-b", "lead-work")
        git(shop, "branch", "-q", "-f", "main", unrelated)
    git(shop, "branch", "-q", f"--set-upstream-to={unrelated}", "main")
    feature = add_worktree(shop, "acme-shop-checkout", None)
    git(feature, "checkout", "-q", "-b", "checkout", "origin/main")
    commit(feature, "checkout.txt", "checkout")

    worktree = _by_path(inventory([make_terminal("t1", cwd=shop)], []))[feature]

    assert (worktree.compared_to, worktree.ahead, worktree.merged) == ("origin/main", 1, False)


def test_user_diff_settings_do_not_change_the_squash_check(shop: Path) -> None:
    worktree = _feature(shop)
    (worktree / "checkout-one.txt").write_text("one\ntwo\nthree\nfour\nfive\n")
    git(worktree, "commit", "-q", "-am", "checkout three")
    _squash_after_other_work(shop, worktree)
    for key, value in [
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("diff.algorithm", "patience"),
        ("diff.context", "7"),
    ]:
        git(shop, "config", "--local", key, value)

    assert _merge_state(shop, worktree) == (True, MergedBy.SQUASH)


def test_the_newest_fetch_of_any_worktree_is_the_last_fetch(tmp_path: Path, shop: Path) -> None:
    add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    git(feature, "fetch", "-q", "origin")
    common = shop / ".git"
    main_fetch = common / "FETCH_HEAD"
    main_fetch.write_text(_FETCH_HEAD_LINE)
    [worktree_fetch] = list((common / "worktrees").glob("*/FETCH_HEAD"))
    now = time.time()
    os.utime(main_fetch, (now - 30 * _DAY_SECONDS, now - 30 * _DAY_SECONDS))
    os.utime(worktree_fetch, (now - 600, now - 600))

    listed = _listed(_ls(tmp_path, [make_terminal("t1", cwd=shop)], "--json", "--no-fetch"))
    hints = _hint_lines(_ls(tmp_path, [make_terminal("t1", cwd=shop)], "--no-fetch"))

    fetched = listed[shop]["last_fetched"]
    assert isinstance(fetched, str)
    assert datetime.fromisoformat(fetched).timestamp() == pytest.approx(now - 600)
    assert hints == []


def _chmod_commit(folder: Path, filename: str) -> None:
    git(folder, "update-index", "--chmod=+x", filename)
    git(folder, "commit", "-q", "-m", f"make {filename} executable")


@pytest.mark.parametrize(
    "squashed, expected",
    [(True, (True, MergedBy.SQUASH)), (False, (False, None))],
    ids=["squashed", "not-merged"],
)
def test_a_mode_only_change_is_compared_not_dropped(
    shop: Path, squashed: bool, expected: tuple[bool | None, MergedBy | None]
) -> None:
    worktree = add_worktree(shop, "acme-shop-checkout", "checkout")
    _chmod_commit(worktree, "README.md")
    commit(shop, "pricing.txt", "pricing")
    if squashed:
        squash_merge(shop, "checkout", "make README.md executable (squashed)")

    assert _merge_state(shop, worktree) == expected


@pytest.mark.parametrize("without_a_patch_id", ["whole-change", "one-own-commit"])
def test_a_change_without_a_patch_id_makes_the_squash_check_unknown(
    shop: Path, monkeypatch: pytest.MonkeyPatch, without_a_patch_id: str
) -> None:
    # A git whose patch-id gives no id for a change (older gits, for a mode-only change).
    worktree = _feature(shop)
    _squash_after_other_work(shop, worktree)
    own_commit = git(worktree, "rev-parse", "HEAD").strip()
    if without_a_patch_id == "whole-change":
        monkeypatch.setattr(
            worktree_git,
            "diff_patch_id",
            lambda *arguments: worktree_git.UNIDENTIFIABLE_PATCH_ID,
        )
    else:
        real = worktree_git.commit_patch_ids

        def without_one(common: Path, commits: list[str]) -> dict[str, str] | None:
            ids = real(common, commits)
            if ids is not None and own_commit in ids:
                ids[own_commit] = worktree_git.UNIDENTIFIABLE_PATCH_ID
            return ids

        monkeypatch.setattr(worktree_git, "commit_patch_ids", without_one)

    assert _merge_state(shop, worktree) == (None, None)


def test_a_failed_base_read_is_retried_by_a_long_running_cache(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _feature(shop)
    _squash_after_other_work(shop, worktree)
    real = worktree_git.commit_patch_ids
    failures = [True]

    def flaky(common: Path, commits: list[str]) -> dict[str, str] | None:
        if failures and failures.pop():
            return None
        return real(common, commits)

    monkeypatch.setattr(worktree_git, "commit_patch_ids", flaky)
    cache = PatchIdCache()
    terminals = [make_terminal("t1", cwd=shop)]

    first = _by_path(inventory(terminals, [], patch_ids=cache))[worktree]
    second = _by_path(inventory(terminals, [], patch_ids=cache))[worktree]

    assert (first.merged, second.merged, second.merged_by) == (None, True, MergedBy.SQUASH)


def test_a_cache_file_that_cannot_be_written_leaves_no_temporary_file(tmp_path: Path) -> None:
    target = tmp_path / "cache" / "sizes.json"
    target.mkdir(parents=True)

    write_json_atomically(target, {"acme-shop": 1})

    assert target.is_dir()
    assert list(target.parent.iterdir()) == [target]


def test_merged_into_names_the_ref_a_branch_matched(tmp_path: Path, shop: Path) -> None:
    add_origin(shop, tmp_path)
    local_only = _feature(shop, "local-only")
    remote_only = _feature(shop, "remote-only")
    git(remote_only, "push", "-q", "origin", "remote-only:main")
    _squash(shop, local_only)

    listed = _listed(_ls(tmp_path, [make_terminal("t1", cwd=shop)], "--json"))
    summary = _rm(tmp_path, local_only, answer="n\n")

    assert (listed[local_only]["merged_by"], listed[local_only]["merged_into"]) == (
        "squash",
        "main",
    )
    assert (listed[remote_only]["merged_by"], listed[remote_only]["merged_into"]) == (
        "git",
        "origin/main",
    )
    assert listed[remote_only]["compared_to"] == "origin/main"
    assert "Merged:     merged (squashed) into main" in summary.stdout


def test_a_branch_merged_only_on_the_remote_is_kept_because_git_does_not_see_it(
    tmp_path: Path, shop: Path
) -> None:
    merged, _later = _stale_local_main(shop, tmp_path)

    result = _rm(tmp_path, merged, answer="y\n")

    assert result.exit_code == 0, result.output
    assert "Merged:     merged into origin/main" in result.stdout
    assert "Branch merged will be kept (git does not see it as merged)." in result.stdout
    assert not merged.exists()
    assert "merged" in branches(shop)


def test_work_on_the_unrelated_project_is_compared_with_its_own_ref(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    unrelated = _unrelated_remote(tmp_path, shop)
    git(shop, "branch", "-q", f"--set-upstream-to={unrelated}", "main")
    frontend_work = add_worktree(shop, "acme-shop-frontend", None)
    git(frontend_work, "checkout", "-q", "-b", "frontend-work", unrelated)
    commit(frontend_work, "button.js", "button")

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    assert (worktrees[frontend_work].compared_to, worktrees[frontend_work].ahead) == (
        unrelated,
        1,
    )
    assert worktrees[shop].compared_to == "origin/main"
