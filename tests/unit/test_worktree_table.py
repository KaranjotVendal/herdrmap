from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import typer
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost
from typer.testing import CliRunner, Result
from worktree_repos import add_worktree, commit, git, make_repository

from herdrmap.core.models import Settings
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    FolderReason,
    FolderVerdict,
    MergedBy,
    TrunkSource,
    Worktree,
)
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.render import repository_hints, worktree_table

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_SHOP = Path("/home/dev/acme-shop")
_HEADINGS = [
    "REPO",
    "BRANCH",
    "OWNER",
    "DIRTY",
    "UNPUSHED",
    "VS TRUNK",
    "LAST COMMIT",
    "FOLDER",
    "STATE",
    "PATH",
]


def _worktree(**changes: Any) -> Worktree:
    # An open, clean worktree of acme-shop on branch stream-a; each case changes what it tests.
    listed = Worktree(
        repo="acme-shop",
        common_dir=_SHOP / ".git",
        path=Path("/home/dev/stream-a"),
        branch="stream-a",
        head="0123456789abcdef",
        is_main=False,
        missing=False,
        uncommitted=0,
        default_branch="main",
        ahead=0,
        merged=False,
        merged_by=None,
        owner=None,
        orphan=False,
        trunk="main",
        trunk_source=TrunkSource.DEFAULT,
        ahead_of_trunk=0,
        behind_trunk=0,
        unpushed=0,
        last_commit_at=_NOW - timedelta(days=4),
        folder_verdict=FolderVerdict.SAFE,
        branch_verdict=BranchVerdict.OPEN,
    )
    return listed.model_copy(update=changes)


def _columns(table: str) -> list[dict[str, str]]:
    # Each row's cells by heading, cut at the headings' positions (the table aligns them).
    header, *rows = table.splitlines()
    headings = [heading for heading in [*_HEADINGS, "SIZE"] if heading in header]
    starts = sorted((header.index(heading), heading) for heading in headings)
    cells: list[dict[str, str]] = []
    for row in rows:
        bounds = zip(starts, [*starts[1:], (None, "")], strict=True)
        cells.append({heading: row[start:end].strip() for (start, heading), (end, _) in bounds})
    return cells


def _cell(worktree: Worktree, heading: str) -> str:
    [row] = _columns(worktree_table([worktree], now=_NOW))
    return row[heading]


@pytest.mark.parametrize(
    "with_sizes, expected",
    [(False, _HEADINGS), (True, [*_HEADINGS[:-1], "SIZE", "PATH"])],
    ids=["without-size", "with-size"],
)
def test_the_header_has_size_only_with_size(with_sizes: bool, expected: list[str]) -> None:
    table = worktree_table([_worktree(size_kib=2048)], now=_NOW, with_sizes=with_sizes)

    header = table.splitlines()[0]
    shown = [heading for heading in [*_HEADINGS, "SIZE"] if heading in header]
    assert sorted(shown, key=header.index) == expected
    assert ("2.0M" in table) is with_sizes


@pytest.mark.parametrize(
    "value, expected", [(0, "0"), (3, "3"), (None, "?")], ids=["zero", "some", "unknown"]
)
@pytest.mark.parametrize("field, heading", [("uncommitted", "DIRTY"), ("unpushed", "UNPUSHED")])
def test_counts_show_zero_and_unknown_alike_in_dirty_and_unpushed(
    field: str, heading: str, value: int | None, expected: str
) -> None:
    assert _cell(_worktree(**{field: value}), heading) == expected


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"ahead_of_trunk": 3, "behind_trunk": 120}, "+3 -120"),
        ({}, "+0 -0"),
        ({"ahead_of_trunk": None, "behind_trunk": 4}, "+? -4"),
        ({"ahead_of_trunk": 2, "behind_trunk": None}, "+2 -?"),
        ({"branch": "main", "is_main": True}, "-"),
        ({"branch": "release-2", "trunk": "release-2"}, "-"),
        ({"branch": "main", "trunk": "release-2"}, "-"),
        ({"branch": None}, "-"),
    ],
    ids=[
        "ahead-and-behind",
        "level",
        "ahead-unknown",
        "behind-unknown",
        "trunk",
        "other-trunk",
        "default-branch",
        "detached",
    ],
)
def test_vs_trunk(changes: dict[str, object], expected: str) -> None:
    assert _cell(_worktree(**changes), "VS TRUNK") == expected


@pytest.mark.parametrize(
    "age, expected",
    [
        (None, "?"),
        (timedelta(seconds=59), "now"),
        (-timedelta(minutes=5), "now"),
        (timedelta(minutes=1), "1m"),
        (timedelta(minutes=59, seconds=59), "59m"),
        (timedelta(hours=1), "1h"),
        (timedelta(hours=23, minutes=59), "23h"),
        (timedelta(days=1), "1d"),
        (timedelta(days=59), "59d"),
        (timedelta(days=60), "2mo"),
        (timedelta(days=91), "2mo"),
        (timedelta(days=92), "3mo"),
        (timedelta(days=400), "13mo"),
        (timedelta(days=729), "23mo"),
        (timedelta(days=731), "2y"),
        (timedelta(days=1100), "3y"),
    ],
    ids=[
        "unknown",
        "under-a-minute",
        "future",
        "minute",
        "under-an-hour",
        "hour",
        "under-a-day",
        "day",
        "under-60-days",
        "60-days-never-shrinks",
        "under-3-months",
        "3-months",
        "months",
        "under-24-months",
        "24-months",
        "years",
    ],
)
def test_last_commit_is_a_compact_age_against_the_given_clock(
    age: timedelta | None, expected: str
) -> None:
    worktree = _worktree(last_commit_at=_NOW - age if age is not None else None)

    assert _cell(worktree, "LAST COMMIT") == expected


@pytest.mark.parametrize(
    "verdict, reason, expected",
    [
        (FolderVerdict.SAFE, None, "safe"),
        (FolderVerdict.ASK, None, "ask"),
        (FolderVerdict.IN_USE, None, "in use"),
        (FolderVerdict.KEEP, FolderReason.MAIN_FOLDER, "keep: main folder"),
        (FolderVerdict.KEEP, FolderReason.UNCOMMITTED, "keep: uncommitted"),
        (FolderVerdict.KEEP, FolderReason.UNPUSHED, "keep: unpushed"),
        (FolderVerdict.KEEP, FolderReason.UNKNOWN, "keep: unknown"),
    ],
)
def test_folder(verdict: FolderVerdict, reason: FolderReason | None, expected: str) -> None:
    worktree = _worktree(folder_verdict=verdict, folder_reason=reason)

    assert _cell(worktree, "FOLDER") == expected


@pytest.mark.parametrize(
    "verdict, done_by, expected",
    [
        (BranchVerdict.DONE, MergedBy.GIT, "done"),
        (BranchVerdict.DONE, None, "done"),
        (BranchVerdict.DONE, MergedBy.SQUASH, "done (squash)"),
        (BranchVerdict.DONE, MergedBy.REBASE, "done (rebase)"),
        (BranchVerdict.DONE, MergedBy.NO_CHANGES, "done (empty)"),
        (BranchVerdict.DONE, MergedBy.PULL_REQUEST, "done (pr)"),
        (BranchVerdict.OPEN, None, "open"),
        (BranchVerdict.STALE, None, "stale"),
        (BranchVerdict.UNKNOWN, None, "unknown"),
        (None, None, "-"),
    ],
)
def test_state(verdict: BranchVerdict | None, done_by: MergedBy | None, expected: str) -> None:
    worktree = _worktree(branch_verdict=verdict, branch_done_by=done_by)

    assert _cell(worktree, "STATE") == expected


def test_the_main_folder_is_labelled_in_folder_and_path() -> None:
    main = _worktree(
        path=_SHOP,
        branch="main",
        is_main=True,
        folder_verdict=FolderVerdict.KEEP,
        folder_reason=FolderReason.MAIN_FOLDER,
    )

    [row] = _columns(worktree_table([main, _worktree(missing=True)], now=_NOW))

    assert (row["FOLDER"], row["PATH"]) == ("keep: main folder", f"{_SHOP} (main folder)")


def _gone(name: str) -> Worktree:
    return _worktree(
        path=Path(f"/home/dev/{name}"),
        branch=name,
        missing=True,
        folder_verdict=FolderVerdict.KEEP,
        folder_reason=FolderReason.GONE,
    )


_PRUNE = f"run: git -C {_SHOP} worktree prune"


@pytest.mark.parametrize(
    "names, expected",
    [
        (["old-cart"], f"acme-shop: 1 folder gone (old-cart); {_PRUNE}"),
        (
            ["stream-a", "stream-b", "old-cart"],
            f"acme-shop: 3 folders gone (stream-a, stream-b, old-cart); {_PRUNE}",
        ),
        (
            ["stream-a", "stream-b", "stream-c", "stream-d", "stream-e"],
            f"acme-shop: 5 folders gone (stream-a, stream-b, stream-c, stream-d, stream-e); "
            f"{_PRUNE}",
        ),
        (
            [f"stream-{letter}" for letter in "abcdefg"],
            f"acme-shop: 7 folders gone (stream-a, stream-b, stream-c, stream-d, stream-e"
            f" and 2 more); {_PRUNE}",
        ),
        (
            ["old/acme-shop-cart", "new/acme-shop-cart", "acme-shop-docs"],
            f"acme-shop: 3 folders gone (old/acme-shop-cart, new/acme-shop-cart, acme-shop-docs);"
            f" {_PRUNE}",
        ),
    ],
    ids=["one", "three", "five", "seven", "shared-names"],
)
def test_gone_folders_are_not_rows_but_one_prune_line(names: list[str], expected: str) -> None:
    main = _worktree(path=_SHOP, branch="main", is_main=True)
    worktrees = [main, *(_gone(name) for name in names)]

    rows = _columns(worktree_table(worktrees, now=_NOW))

    assert [row["PATH"] for row in rows] == [f"{_SHOP} (main folder)"]
    assert repository_hints(worktrees, _NOW) == [expected]


def test_the_lines_under_the_table_go_prune_then_trunk_then_fetch_then_freshness() -> None:
    main = _worktree(
        path=_SHOP,
        branch="main",
        is_main=True,
        has_remote=True,
        compared_to="origin/main",
        trunk="release-2",
        trunk_source=TrunkSource.TRACKED,
        trunk_shown_as="origin/release-2",
        fetched=False,
        fetch_error="network",
    )

    hints = repository_hints([main, _gone("old-cart")], _NOW)

    assert hints == [
        f"acme-shop: 1 folder gone (old-cart); {_PRUNE}",
        "acme-shop: trunk is origin/release-2 (most branches track it)",
        "acme-shop: fetch failed (network); showing what git already knew",
        "acme-shop: never checked against origin/main here (run herdrmap worktree ls --fetch)",
    ]


def test_a_listing_of_only_gone_folders_has_no_rows() -> None:
    assert worktree_table([_gone("old-cart")], now=_NOW) == "no worktrees found"


@pytest.fixture
def shop(tmp_path: Path) -> dict[str, Path]:
    # main (keep: main folder, open), merged (safe, done), unmerged (keep: unpushed, open)
    # and dirty (keep: uncommitted, done: no commits of its own).
    repository = make_repository(tmp_path)
    merged = add_worktree(repository, "stream-merged", "stream-merged")
    commit(merged, "merged.txt", "merged work")
    git(repository, "merge", "-q", "--ff-only", "stream-merged")
    unmerged = add_worktree(repository, "stream-unmerged", "stream-unmerged")
    commit(unmerged, "unmerged.txt", "unmerged work")
    dirty = add_worktree(repository, "stream-dirty", "stream-dirty")
    (dirty / "notes.txt").write_text("draft\n")
    return {"main": repository, "merged": merged, "unmerged": unmerged, "dirty": dirty}


@pytest.fixture
def shop_with_gone(shop: dict[str, Path]) -> dict[str, Path]:
    # The shop plus a gone folder (keep: gone, done: no commits of its own).
    gone = add_worktree(shop["main"], "acme-shop-cart", "old-cart")
    shutil.rmtree(gone)
    return {**shop, "gone": gone}


def _app(tmp_path: Path, shop: dict[str, Path]) -> typer.Typer:
    plugin = WorktreePlugin(
        Settings(worktree_roots=[shop["main"]]),
        size_cache_path=tmp_path / "cache" / "sizes.json",
        patch_id_cache_path=tmp_path / "cache" / "patch_ids.json",
        commit_fact_cache_path=tmp_path / "cache" / "commit_facts.json",
        fetch_record_path=tmp_path / "cache" / "fetches.json",
        wall_clock=lambda: _NOW,
    )
    return create_app(
        hosts={"fake": lambda: FakeTerminalHost(terminals=[])},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )


def _ls(tmp_path: Path, shop: dict[str, Path], *options: str) -> Result:
    return CliRunner().invoke(_app(tmp_path, shop), ["worktree", "ls", "--no-fetch", *options])


def _names(shop: dict[str, Path], paths: list[str]) -> list[str]:
    by_path = {str(path): name for name, path in shop.items()}
    return [by_path[path.removesuffix(" (main folder)")] for path in paths]


@pytest.mark.parametrize(
    "options, expected",
    [
        ([], ["main", "merged", "unmerged", "dirty", "gone"]),
        (["--orphans"], ["merged"]),
        (["--folder", "safe"], ["merged"]),
        (["--folder", "keep"], ["main", "unmerged", "dirty"]),
        (["--folder", "in-use"], []),
        (["--state", "open"], ["main", "unmerged"]),
        (["--state", "done"], ["merged", "dirty"]),
        (["--state", "stale", "--state", "unknown"], []),
        (["--folder", "keep", "--state", "done"], ["dirty"]),
        (["--folder", "keep", "--folder", "safe", "--state", "done"], ["merged", "dirty"]),
        (["--orphans", "--folder", "safe", "--state", "done"], ["merged"]),
        (["--orphans", "--state", "open"], []),
    ],
    ids=[
        "none",
        "orphans",
        "folder",
        "folder-keep",
        "folder-in-use",
        "state",
        "state-done",
        "two-states",
        "folder-and-state",
        "two-folders-and-state",
        "orphans-and-filters",
        "orphans-and-a-contradicting-state",
    ],
)
def test_folder_and_state_filters_select_the_same_worktrees_in_text_and_json(
    tmp_path: Path, shop_with_gone: dict[str, Path], options: list[str], expected: list[str]
) -> None:
    # A gone folder is never a row, so it is in the JSON only without --folder and --state
    # (it would match --folder keep and --state done).
    shop = shop_with_gone
    text = _ls(tmp_path, shop, *options)
    document = _ls(tmp_path, shop, "--json", *options)

    assert text.exit_code == 0, text.output
    assert document.exit_code == 0, document.output
    table, _separator, _hints = text.stdout.partition("\n\n")
    rows = [] if table.strip() == "no worktrees found" else _columns(table)
    parsed = json.loads(document.stdout)
    assert parsed["version"] == 1
    listed = _names(shop, [worktree["path"] for worktree in parsed["worktrees"]])
    assert _names(shop, [row["PATH"] for row in rows]) == [
        name for name in listed if name != "gone"
    ]
    assert sorted(listed) == sorted(expected)


@pytest.mark.parametrize(
    "option, value", [("--folder", "in_use"), ("--folder", "gone"), ("--state", "merged")]
)
def test_a_filter_value_outside_the_choices_is_a_usage_error(
    tmp_path: Path, shop: dict[str, Path], option: str, value: str
) -> None:
    assert _ls(tmp_path, shop, option, value).exit_code == 2


# Every key of one worktree in `worktree ls --json` version 1, in order.
_JSON_KEYS = [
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
    "trunk",
    "trunk_source",
    "trunk_compared_to",
    "ahead_of_trunk",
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
]


@pytest.mark.parametrize(
    "options",
    [
        ["--folder", "safe", "--folder", "ask", "--folder", "keep", "--folder", "in-use"],
        ["--state", "done", "--state", "open", "--state", "stale", "--state", "unknown"],
    ],
    ids=["every-folder", "every-state"],
)
def test_json_is_byte_identical_when_every_worktree_matches_the_filters(
    tmp_path: Path, shop: dict[str, Path], options: list[str]
) -> None:
    plain = _ls(tmp_path, shop, "--json")
    filtered = _ls(tmp_path, shop, "--json", *options)

    assert plain.exit_code == 0, plain.output
    assert filtered.stdout == plain.stdout
    document = json.loads(plain.stdout)
    assert list(document) == ["version", "worktrees"]
    assert {tuple(worktree) for worktree in document["worktrees"]} == {tuple(_JSON_KEYS)}
