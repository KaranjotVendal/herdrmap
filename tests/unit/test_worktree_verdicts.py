from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner
from worktree_repos import add_origin, add_worktree, commit, git, make_repository, squash_merge

from herdrmap.core.models import Settings, TerminalState
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees.ignored import DEFAULT_REBUILDABLE, precious_paths
from herdrmap.plugins.worktrees.inventory import VerdictSettings, inventory, read_for_removal
from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    FolderReason,
    FolderVerdict,
    MergedBy,
    Worktree,
)
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.plugins.worktrees.verdicts import (
    BranchFacts,
    FolderFacts,
    branch_verdict,
    folder_verdict,
    needs_ignored_files,
)

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


# A clean, unused, pushed worktree folder; each case changes what it tests.
_CLEAN = FolderFacts(
    in_use=False, is_main=False, missing=False, uncommitted=0, unpushed=0, precious_ignored=[]
)


def _folder(**changes: Any) -> FolderFacts:
    return replace(_CLEAN, **changes)


@pytest.mark.parametrize(
    "facts, expected",
    [
        (_folder(), (FolderVerdict.SAFE, None)),
        (_folder(in_use=True, is_main=True, uncommitted=3), (FolderVerdict.IN_USE, None)),
        (_folder(is_main=True, missing=True), (FolderVerdict.KEEP, FolderReason.MAIN_FOLDER)),
        (_folder(missing=True, uncommitted=None), (FolderVerdict.KEEP, FolderReason.GONE)),
        (_folder(uncommitted=None), (FolderVerdict.KEEP, FolderReason.UNKNOWN)),
        (_folder(unpushed=None), (FolderVerdict.KEEP, FolderReason.UNKNOWN)),
        (_folder(precious_ignored=None), (FolderVerdict.KEEP, FolderReason.UNKNOWN)),
        (_folder(uncommitted=None, unpushed=2), (FolderVerdict.KEEP, FolderReason.UNKNOWN)),
        (_folder(uncommitted=2, unpushed=1), (FolderVerdict.KEEP, FolderReason.UNCOMMITTED)),
        (
            _folder(unpushed=1, precious_ignored=[".env"]),
            (FolderVerdict.KEEP, FolderReason.UNPUSHED),
        ),
        (_folder(precious_ignored=[".env", "data/"]), (FolderVerdict.ASK, None)),
        (
            _folder(detached=True, unpushed=2, detached_commit_on_a_branch=False),
            (FolderVerdict.KEEP, FolderReason.UNPUSHED),
        ),
        (
            _folder(detached=True, unpushed=2, detached_commit_on_a_branch=True),
            (FolderVerdict.SAFE, None),
        ),
        (
            _folder(detached=True, unpushed=2, detached_commit_on_a_branch=None),
            (FolderVerdict.KEEP, FolderReason.UNKNOWN),
        ),
        (_folder(detached=True, unpushed=0), (FolderVerdict.SAFE, None)),
    ],
    ids=[
        "safe",
        "in-use-wins-over-everything",
        "main-folder-wins-over-gone",
        "gone-wins-over-unknown",
        "status-unknown",
        "unpushed-unknown",
        "ignored-unknown",
        "unknown-wins-over-unpushed",
        "uncommitted-wins-over-unpushed",
        "unpushed-wins-over-ask",
        "ask-for-precious-files",
        "detached-commit-only-here",
        "detached-commit-on-a-local-branch",
        "detached-commit-unreadable",
        "detached-commit-on-a-remote-or-trunk",
    ],
)
def test_the_folder_verdict_is_the_first_matching_row(
    facts: FolderFacts, expected: tuple[FolderVerdict, FolderReason | None]
) -> None:
    assert folder_verdict(facts) == expected


@pytest.mark.parametrize(
    "facts, needed",
    [
        (_folder(precious_ignored=None), True),
        (_folder(detached=True, unpushed=2, detached_commit_on_a_branch=True), True),
        (_folder(in_use=True), False),
        (_folder(is_main=True), False),
        (_folder(missing=True), False),
        (_folder(uncommitted=None), False),
        (_folder(uncommitted=1), False),
        (_folder(unpushed=1), False),
        (_folder(detached=True, unpushed=2, detached_commit_on_a_branch=False), False),
    ],
    ids=[
        "otherwise-safe",
        "detached-on-a-branch",
        "in-use",
        "main-folder",
        "gone",
        "unknown",
        "uncommitted",
        "unpushed",
        "detached-only-here",
    ],
)
def test_ignored_files_are_read_only_for_an_otherwise_safe_folder(
    facts: FolderFacts, needed: bool
) -> None:
    assert needs_ignored_files(facts) is needed


# A pushed branch merged into neither trunk nor the default branch, committed today; each
# case changes what it tests.
_OPEN = BranchFacts(
    branch="stream-checkout",
    is_base_branch=False,
    merged_into_trunk=False,
    trunk_merged_by=None,
    merged_into_default=False,
    default_merged_by=None,
    remote_branch_exists=True,
    newest_commit_at=_NOW,
)


def _branch(**changes: Any) -> BranchFacts:
    return replace(_OPEN, **changes)


_OLD = _NOW - timedelta(days=31)


@pytest.mark.parametrize(
    "facts, stale_days, expected",
    [
        (_branch(), 30, (BranchVerdict.OPEN, None)),
        (_branch(branch=None, merged_into_trunk=True), 30, (None, None)),
        (
            _branch(is_base_branch=True, merged_into_trunk=True, trunk_merged_by=MergedBy.GIT),
            30,
            (BranchVerdict.OPEN, None),
        ),
        (
            _branch(is_base_branch=True, newest_commit_at=_OLD),
            30,
            (BranchVerdict.OPEN, None),
        ),
        (
            _branch(merged_into_trunk=True, trunk_merged_by=MergedBy.SQUASH),
            30,
            (BranchVerdict.DONE, MergedBy.SQUASH),
        ),
        (
            _branch(merged_into_default=True, default_merged_by=MergedBy.GIT),
            30,
            (BranchVerdict.DONE, MergedBy.GIT),
        ),
        (
            _branch(
                merged_into_trunk=None,
                merged_into_default=True,
                default_merged_by=MergedBy.PULL_REQUEST,
            ),
            30,
            (BranchVerdict.DONE, MergedBy.PULL_REQUEST),
        ),
        (_branch(merged_into_trunk=None, newest_commit_at=_OLD), 30, (BranchVerdict.UNKNOWN, None)),
        (_branch(merged_into_default=None), 30, (BranchVerdict.UNKNOWN, None)),
        (_branch(newest_commit_at=_OLD), 30, (BranchVerdict.STALE, None)),
        (_branch(newest_commit_at=_NOW - timedelta(days=29)), 30, (BranchVerdict.OPEN, None)),
        (_branch(newest_commit_at=_NOW - timedelta(days=8)), 7, (BranchVerdict.STALE, None)),
        (
            _branch(remote_branch_exists=False, newest_commit_at=_OLD),
            30,
            (BranchVerdict.OPEN, None),
        ),
        (_branch(newest_commit_at=None), 30, (BranchVerdict.OPEN, None)),
        (
            _branch(newest_commit_at=_OLD, merged_into_trunk=True, trunk_merged_by=MergedBy.REBASE),
            30,
            (BranchVerdict.DONE, MergedBy.REBASE),
        ),
    ],
    ids=[
        "open",
        "detached-has-none",
        "trunk-or-default-branch-never-done",
        "trunk-or-default-branch-never-stale",
        "done-into-trunk",
        "done-into-the-default-branch",
        "done-by-pull-request-while-trunk-unknown",
        "unknown-is-never-stale",
        "default-unknown-is-unknown",
        "stale",
        "younger-than-the-limit",
        "stale-limit-from-the-setting",
        "no-remote-branch-is-never-stale",
        "no-commit-time-is-open",
        "done-wins-over-stale",
    ],
)
def test_the_branch_verdict_follows_the_rules(
    facts: BranchFacts,
    stale_days: int,
    expected: tuple[BranchVerdict | None, MergedBy | None],
) -> None:
    assert branch_verdict(facts, now=_NOW, stale_days=stale_days) == expected


@pytest.mark.parametrize(
    "path, extra, precious",
    [
        ("node_modules/", [], False),
        (".venv/", [], False),
        ("web/node_modules/", [], False),
        ("src/acme_shop/__pycache__/", [], False),
        ("acme_shop.egg-info/", [], False),
        ("src/pricing.pyc", [], False),
        (".DS_Store", [], False),
        ("build/", [], False),
        (".env", [], True),
        ("data/", [], True),
        ("shop.sqlite", [], True),
        (".idea/", [], True),
        ("shop.sqlite", ["*.sqlite"], False),
        ("data/", ["data"], False),
        ("fixtures/large/", ["fixtures/*"], False),
        (".env", ["*.sqlite"], True),
        ("tmp/", [], False),
        ("web/out/", [], False),
        (".terraform/", [], False),
        ("e2e/playwright-report/", [], False),
        ("terraform.tfstate", [], True),
        ("infra/terraform.tfvars", [], True),
        ("data/", [], True),
    ],
)
def test_ignored_paths_are_precious_unless_rebuildable(
    path: str, extra: list[str], precious: bool
) -> None:
    assert precious_paths([path], extra) == ([path] if precious else [])


def test_every_default_rebuildable_name_is_rebuildable() -> None:
    names = [pattern.replace("*", "acme") for pattern in DEFAULT_REBUILDABLE]

    assert precious_paths(names) == []


def _by_path(worktrees: list[Worktree]) -> dict[Path, Worktree]:
    return {worktree.path: worktree for worktree in worktrees}


def _pushed_shop(parent: Path) -> tuple[Path, dict[str, Path]]:
    # acme-shop with a bare origin and four worktrees: a branch never pushed, one pushed, one
    # pushed, merged into main and deleted on origin, and one pushed and deleted on origin
    # without being merged.
    shop = make_repository(parent)
    add_origin(shop, parent)
    worktrees: dict[str, Path] = {}
    for name in ("local", "pushed", "merged", "dropped"):
        worktree = add_worktree(shop, f"acme-shop-{name}", f"{name}-work")
        commit(worktree, f"{name}.txt", f"{name} work")
        if name != "local":
            git(worktree, "push", "-q", "-u", "origin", f"{name}-work")
        worktrees[name] = worktree
    git(shop, "merge", "-q", "--ff-only", "merged-work")
    git(shop, "push", "-q", "origin", "main")
    git(shop, "push", "-q", "origin", "--delete", "merged-work", "dropped-work")
    return shop, worktrees


def _facts(worktree: Worktree) -> tuple[object, ...]:
    return (
        worktree.unpushed,
        worktree.upstream,
        worktree.upstream_gone,
        worktree.folder_verdict,
        worktree.folder_reason,
        worktree.branch_verdict,
        worktree.branch_done_by,
    )


def test_unpushed_commits_and_gone_upstreams(tmp_path: Path) -> None:
    shop, worktrees = _pushed_shop(tmp_path)

    listed = _by_path(inventory([], [shop]))

    assert {name: _facts(listed[path]) for name, path in worktrees.items()} == {
        "local": (1, None, None, FolderVerdict.KEEP, FolderReason.UNPUSHED, "open", None),
        "pushed": (0, "origin/pushed-work", False, FolderVerdict.SAFE, None, "open", None),
        "merged": (0, "origin/merged-work", True, FolderVerdict.SAFE, None, "done", MergedBy.GIT),
        "dropped": (
            1,
            "origin/dropped-work",
            True,
            FolderVerdict.KEEP,
            FolderReason.UNPUSHED,
            "open",
            None,
        ),
    }
    main = listed[shop]
    assert (main.folder_verdict, main.folder_reason, main.branch_verdict) == (
        FolderVerdict.KEEP,
        FolderReason.MAIN_FOLDER,
        BranchVerdict.OPEN,
    )
    assert (main.upstream, main.upstream_gone, main.behind_trunk) == ("origin/main", False, 0)
    assert listed[worktrees["pushed"]].behind_trunk == 1


@pytest.mark.parametrize(
    "days_later, stale_days, expected",
    [(0, 30, "open"), (31, 30, "stale"), (8, 7, "stale"), (6, 7, "open")],
)
def test_a_pushed_branch_goes_stale_after_the_limit(
    tmp_path: Path, days_later: int, stale_days: int, expected: str
) -> None:
    shop, worktrees = _pushed_shop(tmp_path)
    later = datetime.now(tz=UTC) + timedelta(days=days_later)

    listed = _by_path(
        inventory([], [shop], verdict_settings=VerdictSettings(now=later, stale_days=stale_days))
    )

    verdicts = {name: listed[path].branch_verdict for name, path in worktrees.items()}
    # Never pushed and deleted on origin: never stale; merged: done.
    assert verdicts == {"local": "open", "pushed": expected, "merged": "done", "dropped": "open"}


def _commit_dated(folder: Path, filename: str, date: str) -> None:
    # A commit whose committer date is `date`.
    (folder / filename).write_text(f"{filename}\n")
    git(folder, "add", filename)
    subprocess.run(
        ["git", "-C", str(folder), "commit", "-q", "-m", filename],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_COMMITTER_DATE": date},
    )


def test_last_commit_at_is_head_s_committer_date_in_utc(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    stream = add_worktree(shop, "acme-shop-stream", "stream-work")
    detached = add_worktree(shop, "acme-shop-detached", None)
    _commit_dated(stream, "dated.txt", "2026-01-02T03:04:05+02:00")
    _commit_dated(detached, "probe.txt", "2026-02-03T04:05:06-05:00")

    listed = _by_path(inventory([], [shop]))

    assert listed[stream].last_commit_at == datetime(2026, 1, 2, 1, 4, 5, tzinfo=UTC)
    assert listed[detached].last_commit_at == datetime(2026, 2, 3, 9, 5, 6, tzinfo=UTC)
    assert json.loads(listed[stream].model_dump_json())["last_commit_at"] == "2026-01-02T01:04:05Z"


def _ignoring_shop(parent: Path) -> Path:
    # acme-shop whose .gitignore ignores rebuildable and precious paths alike.
    shop = make_repository(parent)
    (shop / ".gitignore").write_text("node_modules/\n.venv/\n.env\ndata/\n*.sqlite\n")
    git(shop, "add", ".gitignore")
    git(shop, "commit", "-q", "-m", "ignore")
    return shop


def _fill(folder: Path, paths: list[str]) -> None:
    for path in paths:
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("kept\n")


@pytest.mark.parametrize(
    "paths, rebuildable, expected",
    [
        (["node_modules/left-pad/index.js", ".venv/bin/python"], (), ([], FolderVerdict.SAFE)),
        ([".env", "data/rows.csv", "data/more/rows.csv"], (), ([".env", "data/"], "ask")),
        (["shop.sqlite", "node_modules/x.js"], ("*.sqlite",), ([], FolderVerdict.SAFE)),
        (["shop.sqlite", "data/rows.csv"], ("data",), (["shop.sqlite"], "ask")),
    ],
    ids=["rebuildable-only", "precious", "setting-pattern", "setting-name"],
)
def test_ignored_files_ask_only_when_precious_and_leave_dirty_alone(
    tmp_path: Path,
    paths: list[str],
    rebuildable: tuple[str, ...],
    expected: tuple[list[str], FolderVerdict],
) -> None:
    shop = _ignoring_shop(tmp_path)
    stream = add_worktree(shop, "acme-shop-stream", "stream-work")
    _fill(stream, paths)
    (stream / "notes.txt").write_text("untracked\n")

    settings = VerdictSettings(now=datetime.now(tz=UTC), rebuildable=rebuildable)
    listed = _by_path(inventory([], [shop], verdict_settings=settings))[stream]

    # notes.txt is the only uncommitted entry: ignored files never count. With it, the folder
    # is kept whatever is ignored, so ignored files are not read (null).
    assert (listed.uncommitted, listed.folder_verdict, listed.folder_reason) == (
        1,
        FolderVerdict.KEEP,
        FolderReason.UNCOMMITTED,
    )
    assert listed.precious_ignored is None
    (stream / "notes.txt").unlink()
    cleaned = _by_path(inventory([], [shop], verdict_settings=settings))[stream]
    assert (cleaned.uncommitted, cleaned.precious_ignored, cleaned.folder_verdict) == (
        0,
        expected[0],
        expected[1],
    )


def test_trunk_and_default_branch_verdicts_when_they_differ(tmp_path: Path) -> None:
    # Trunk is release-2 (set in config). hotfix is merged into main only, feature into
    # release-2 only: both done. release-2's own worktree is never done.
    shop = make_repository(tmp_path)
    release = add_worktree(shop, "acme-shop-release", "release-2")
    commit(release, "release.txt", "release work")
    hotfix = add_worktree(shop, "acme-shop-hotfix", "hotfix")
    commit(hotfix, "hotfix.txt", "hotfix")
    git(shop, "merge", "-q", "--ff-only", "hotfix")
    git(release, "checkout", "-q", "-b", "feature")
    commit(release, "feature.txt", "feature")
    git(release, "checkout", "-q", "release-2")
    git(release, "merge", "-q", "--ff-only", "feature")
    feature = (tmp_path / "acme-shop-feature").resolve()
    git(shop, "worktree", "add", "-q", str(feature), "feature")
    open_work = (tmp_path / "acme-shop-open").resolve()
    git(shop, "worktree", "add", "-q", "-b", "open-work", str(open_work), "release-2")
    commit(open_work, "open.txt", "open work")

    listed = _by_path(inventory([], [shop], trunks={shop: "release-2"}))

    verdicts = {
        path: (listed[path].branch_verdict, listed[path].branch_done_by)
        for path in (shop, release, hotfix, feature, open_work)
    }
    assert verdicts == {
        shop: (BranchVerdict.OPEN, None),
        release: (BranchVerdict.OPEN, None),
        hotfix: (BranchVerdict.DONE, MergedBy.GIT),
        feature: (BranchVerdict.DONE, MergedBy.GIT),
        open_work: (BranchVerdict.OPEN, None),
    }
    assert {listed[path].trunk for path in verdicts} == {"release-2"}
    # Without a remote, only trunk's commits are not unpushed. hotfix's commit is on no remote
    # branch and not on trunk, but the branch is done (merged into main), so its folder
    # counts nothing as unpushed and is safe; open-work's is kept.
    unpushed = {path: listed[path].unpushed for path in (feature, open_work, hotfix)}
    assert unpushed == {feature: 0, open_work: 1, hotfix: 1}
    assert listed[open_work].folder_reason == FolderReason.UNPUSHED
    assert {listed[path].folder_verdict for path in (feature, hotfix)} == {FolderVerdict.SAFE}


def test_a_detached_head_counts_as_unpushed_only_when_no_branch_holds_it(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    at_main = add_worktree(shop, "acme-shop-at-main", None)
    alone = add_worktree(shop, "acme-shop-alone", None)
    commit(alone, "alone.txt", "only here")
    on_branch = add_worktree(shop, "acme-shop-on-branch", None)
    commit(on_branch, "kept.txt", "kept on a branch")
    git(on_branch, "branch", "kept-work")

    listed = _by_path(inventory([], [shop]))

    facts = {
        path: (
            listed[path].branch_verdict,
            listed[path].unpushed,
            listed[path].folder_verdict,
            listed[path].folder_reason,
        )
        for path in (at_main, alone, on_branch)
    }
    assert facts == {
        at_main: (None, 0, FolderVerdict.SAFE, None),
        alone: (None, 1, FolderVerdict.KEEP, FolderReason.UNPUSHED),
        on_branch: (None, 1, FolderVerdict.SAFE, None),
    }


@pytest.mark.parametrize(
    "state, expected",
    [(TerminalState.LIVE, FolderVerdict.IN_USE), (TerminalState.FINISHED, FolderVerdict.KEEP)],
)
def test_a_live_session_inside_makes_the_folder_in_use(
    tmp_path: Path, state: TerminalState, expected: FolderVerdict
) -> None:
    shop = make_repository(tmp_path)
    stream = add_worktree(shop, "acme-shop-stream", "stream-work")
    commit(stream, "stream.txt", "stream work")
    (stream / "docs").mkdir()

    listed = _by_path(inventory([make_terminal("t1", cwd=stream / "docs", state=state)], [shop]))

    assert listed[stream].folder_verdict == expected


def _plugin(tmp_path: Path, settings: Settings, now: datetime) -> WorktreePlugin:
    return WorktreePlugin(
        settings,
        size_cache_path=tmp_path / "cache" / "sizes.json",
        patch_id_cache_path=tmp_path / "cache" / "patch_ids.json",
        commit_fact_cache_path=tmp_path / "cache" / "commit_facts.json",
        fetch_record_path=tmp_path / "cache" / "fetches.json",
        contribution_ttl=0,
        wall_clock=lambda: now,
    )


def test_worktree_ls_json_follows_the_stale_and_rebuildable_settings(tmp_path: Path) -> None:
    shop, worktrees = _pushed_shop(tmp_path)
    _fill(worktrees["pushed"], ["fixtures/orders.json"])
    (shop / ".git" / "info" / "exclude").write_text("fixtures/\n")
    settings = Settings(
        worktree_roots=[shop], worktree_stale_days=7, worktree_rebuildable=["fixtures"]
    )
    plugin = _plugin(tmp_path, settings, datetime.now(tz=UTC) + timedelta(days=8))
    app = create_app(
        hosts={"fake": lambda: FakeTerminalHost(terminals=[])},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )

    result = CliRunner().invoke(app, ["worktree", "ls", "--no-fetch", "--json"])

    assert result.exit_code == 0, result.output
    pushed = {
        worktree["path"]: worktree for worktree in json.loads(result.stdout)["worktrees"]
    }.get(str(worktrees["pushed"]))
    assert pushed is not None
    assert (pushed["branch_verdict"], pushed["precious_ignored"], pushed["folder_verdict"]) == (
        "stale",
        [],
        "safe",
    )


def test_map_extras_gain_the_verdicts_trunk_and_last_commit(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    stream = add_worktree(shop, "acme-shop-stream", "stream-work")
    commit(stream, "stream.txt", "stream work")
    plugin = _plugin(tmp_path, Settings(), datetime.now(tz=UTC))

    contribution = plugin.contribute([make_terminal("t1", cwd=stream)])

    extras = contribution.extras["t1"]
    assert isinstance(extras, dict)
    added = {key: extras[key] for key in ("folder_verdict", "branch_verdict", "trunk")}
    assert added == {"folder_verdict": "in_use", "branch_verdict": "open", "trunk": "main"}
    assert isinstance(extras["last_commit_at"], str)
    assert extras["last_commit_at"].endswith("Z")
    assert (extras["branch"], extras["uncommitted"], extras["merged"]) == ("stream-work", 0, False)


def test_a_squash_merged_branch_whose_remote_was_deleted_is_done_and_its_folder_safe(
    tmp_path: Path,
) -> None:
    shop = make_repository(tmp_path)
    add_origin(shop, tmp_path)
    stream = add_worktree(shop, "acme-shop-stream", "stream-work")
    commit(stream, "one.txt", "stream one")
    commit(stream, "two.txt", "stream two")
    git(stream, "push", "-q", "-u", "origin", "stream-work")
    squash_merge(shop, "stream-work", "stream work (squashed)")
    git(shop, "push", "-q", "origin", "main")
    git(shop, "push", "-q", "origin", "--delete", "stream-work")
    git(shop, "fetch", "-q", "--prune", "origin")

    listed = _by_path(inventory([], [shop]))[stream]

    assert (listed.branch_verdict, listed.branch_done_by, listed.upstream_gone) == (
        BranchVerdict.DONE,
        MergedBy.SQUASH,
        True,
    )
    # Its two commits are on no remote branch, but their change is on trunk.
    assert (listed.unpushed, listed.folder_verdict, listed.folder_reason) == (
        2,
        FolderVerdict.SAFE,
        None,
    )


@pytest.mark.parametrize(
    "tracks_base, pushed_by_name, expected",
    [
        (True, False, "open"),
        (True, True, "stale"),
        (False, True, "stale"),
        (False, False, "open"),
    ],
    ids=[
        "tracks-the-default-branch-only",
        "tracks-the-default-branch-and-pushed",
        "no-upstream-but-pushed",
        "no-upstream-never-pushed",
    ],
)
def test_only_the_branch_s_own_remote_branch_makes_it_stale(
    tmp_path: Path, tracks_base: bool, pushed_by_name: bool, expected: str
) -> None:
    # A branch made from origin/main tracks it: that is its base, not its own remote branch.
    shop = make_repository(tmp_path)
    add_origin(shop, tmp_path)
    stream = (tmp_path / "acme-shop-stream").resolve()
    base = ["--track", "-b", "stream-work", str(stream), "origin/main"]
    git(
        shop,
        "worktree",
        "add",
        "-q",
        *(base if tracks_base else ["-b", "stream-work", str(stream)]),
    )
    commit(stream, "stream.txt", "stream work")
    if pushed_by_name:
        git(stream, "push", "-q", "origin", "stream-work")
    later = VerdictSettings(now=datetime.now(tz=UTC) + timedelta(days=31))

    listed = _by_path(inventory([], [shop], verdict_settings=later))[stream]

    assert listed.branch_verdict == expected
    assert listed.upstream == ("origin/main" if tracks_base else None)


def test_one_unreadable_detached_commit_does_not_hide_the_others_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = make_repository(tmp_path)
    detached = [add_worktree(shop, f"acme-shop-probe-{number}", None) for number in range(2)]
    for number, folder in enumerate(detached):
        commit(folder, f"probe-{number}.txt", f"probe {number}")
    real_commit_times = worktree_git.commit_times

    def failing_together(common: Path, commits: list[str]) -> dict[str, int] | None:
        return None if len(commits) > 1 else real_commit_times(common, commits)

    monkeypatch.setattr(worktree_git, "commit_times", failing_together)

    listed = _by_path(inventory([], [shop]))

    assert all(listed[folder].last_commit_at is not None for folder in detached)


def _must_not_run(*arguments: object) -> None:
    raise AssertionError(f"a read ran that worktree rm leaves out: {arguments}")


def test_worktree_rm_s_read_lists_unpushed_commits_and_leaves_ignored_files_to_rm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = make_repository(tmp_path)
    detached = add_worktree(shop, "acme-shop-detached", None)
    commit(detached, "probe.txt", "probe")
    for name in ("ignored_paths", "commits_behind"):
        monkeypatch.setattr(worktree_git, name, _must_not_run)
    git_reads: list[tuple[list[str], bytes]] = []
    real_run_bytes = worktree_git._run_bytes  # noqa: SLF001 - spying on how git is called

    def recorded_run_bytes(args: list[str], stdin: bytes, **options: Any) -> bytes | None:
        git_reads.append((args, stdin))
        return real_run_bytes(args, stdin, **options)

    monkeypatch.setattr(worktree_git, "_run_bytes", recorded_run_bytes)

    found = read_for_removal(
        worktree_git.common_dir(shop) or shop, detached, [], patch_ids=PatchIdCache()
    )

    assert found is not None
    # The excluded commits (here the trunk's) go to git log on stdin, never on its argv.
    main = git(shop, "rev-parse", "main").strip()
    [(log_args, log_stdin)] = [(args, stdin) for args, stdin in git_reads if "log" in args]
    assert "--stdin" in log_args
    assert not any(main in argument for argument in log_args)
    assert f"^{main}\n".encode() in log_stdin
    probe = git(detached, "log", "-1", "--format=%h %s").strip()
    assert found.unpushed_commits == [probe]
    worktree = found.worktree
    assert (worktree.uncommitted, worktree.unpushed, worktree.behind_trunk) == (0, 1, None)
    assert (worktree.folder_verdict, worktree.folder_reason) == (
        FolderVerdict.KEEP,
        FolderReason.UNPUSHED,
    )
    assert worktree.precious_ignored is None
