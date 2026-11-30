from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner
from worktree_repos import (
    add_origin,
    add_worktree,
    commit,
    git,
    make_repository,
    push_branch,
    squash_merge,
)

from herdrmap.core.models import Settings, Terminal
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import commit_facts
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees.commit_facts import CommitFactCache
from herdrmap.plugins.worktrees.inventory import discover_repositories, inventory
from herdrmap.plugins.worktrees.models import MergedBy, Worktree, WorktreeListing
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.squash import PatchIdCache

type GitCalls = Callable[[], list[str]]


@pytest.fixture
def git_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitCalls:
    # A stand-in git first on PATH that writes each command line to a log and runs the real
    # git; calling the fixture's value returns the lines logged since the last call.
    real_git = shutil.which("git")
    assert real_git is not None
    stand_in_folder = tmp_path / "stand-in-bin"
    stand_in_folder.mkdir()
    log = tmp_path / "git-calls.log"
    stand_in = stand_in_folder / "git"
    stand_in.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{real_git}" "$@"\n')
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in_folder}:{os.environ['PATH']}")

    def calls() -> list[str]:
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return lines

    return calls


def _status_calls(lines: list[str]) -> int:
    return sum(" status " in f" {line} " for line in lines)


def _ignored_scans(lines: list[str]) -> int:
    return sum(" ls-files " in f" {line} " for line in lines)


def _plugin(tmp_path: Path) -> WorktreePlugin:
    return WorktreePlugin(
        Settings(),
        patch_id_cache_path=tmp_path / "cache" / "patch_ids.json",
        commit_fact_cache_path=tmp_path / "cache" / "commit_facts.json",
        contribution_ttl=0,
    )


def _shop_with_every_kind(parent: Path) -> tuple[Path, dict[str, Path]]:
    shop = make_repository(parent)
    merged = add_worktree(shop, "acme-shop-merged", "merged-work")
    commit(merged, "merged.txt", "merged work")
    git(shop, "merge", "-q", "--ff-only", "merged-work")
    squashed = add_worktree(shop, "acme-shop-squashed", "squashed-work")
    commit(squashed, "squashed-one.txt", "squashed one")
    commit(squashed, "squashed-two.txt", "squashed two")
    commit(shop, "pricing.txt", "pricing")
    squash_merge(shop, "squashed-work", "squashed work (squashed)")
    unmerged = add_worktree(shop, "acme-shop-unmerged", "unmerged-work")
    commit(unmerged, "unmerged.txt", "unmerged work")
    dirty = add_worktree(shop, "acme-shop-dirty", "dirty-work")
    (dirty / "draft.txt").write_text("draft\n")
    detached = add_worktree(shop, "acme-shop-detached", None)
    gone = add_worktree(shop, "acme-shop-gone", "gone-work")
    shutil.rmtree(gone)
    worktrees = {
        "main": shop,
        "merged": merged,
        "squashed": squashed,
        "unmerged": unmerged,
        "dirty": dirty,
        "detached": detached,
        "gone": gone,
    }
    return shop, worktrees


def _terminals(worktrees: dict[str, Path]) -> list[Terminal]:
    return [
        make_terminal(f"t-{name}", cwd=path) for name, path in worktrees.items() if path.is_dir()
    ]


def _state(worktree: Worktree) -> tuple[object, ...]:
    return (
        worktree.uncommitted,
        worktree.ahead,
        worktree.merged,
        worktree.merged_by,
        worktree.missing,
    )


def test_cold_warm_and_cache_free_runs_give_the_same_worktrees(tmp_path: Path) -> None:
    _shop, worktrees = _shop_with_every_kind(tmp_path)
    terminals = _terminals(worktrees)
    plugin = _plugin(tmp_path)

    cold = plugin.contribute(terminals).model_dump(mode="json")
    warm = plugin.contribute(terminals).model_dump(mode="json")
    cached_listing = inventory(
        terminals, [], commit_facts=CommitFactCache(tmp_path / "cache" / "commit_facts.json")
    )
    cache_free_listing = inventory(terminals, [], commit_facts=CommitFactCache())

    assert warm == cold
    assert (
        WorktreeListing(worktrees=cached_listing).model_dump_json()
        == WorktreeListing(worktrees=cache_free_listing).model_dump_json()
    )
    states = {worktree.path: _state(worktree) for worktree in cache_free_listing}
    assert states == {
        worktrees["main"]: (0, 0, True, MergedBy.GIT, False),
        worktrees["merged"]: (0, 0, True, MergedBy.GIT, False),
        worktrees["squashed"]: (0, 2, True, MergedBy.SQUASH, False),
        worktrees["unmerged"]: (0, 1, False, None, False),
        worktrees["dirty"]: (1, 0, True, MergedBy.GIT, False),
        worktrees["detached"]: (0, 0, True, MergedBy.GIT, False),
        worktrees["gone"]: (None, 0, True, MergedBy.GIT, True),
    }
    extras = cold["extras"]
    assert isinstance(extras, dict)
    assert {extra["path"] for extra in extras.values()} == {
        str(path) for path in worktrees.values() if path.is_dir()
    }
    assert json.loads((tmp_path / "cache" / "commit_facts.json").read_text())["version"] == 1


def _shop_with_merged_worktrees(parent: Path, count: int, *, with_trunk: bool) -> list[Path]:
    # The main checkout and `count` worktrees, each with its own commit fast-forwarded into
    # main, so every one is merged and none needs a squash check. `with_trunk`: each stream
    # branch tracks origin/release-2, which is then the trunk.
    shop = make_repository(parent)
    if with_trunk:
        add_origin(shop, parent)
        push_branch(shop, "release-2", 1)
    paths = [shop]
    for index in range(count):
        worktree = add_worktree(shop, f"acme-shop-stream-{index}", f"stream-{index}")
        commit(worktree, f"stream-{index}.txt", f"stream {index}")
        git(shop, "merge", "-q", "--ff-only", f"stream-{index}")
        if with_trunk:
            git(shop, "branch", "-q", "--set-upstream-to=origin/release-2", f"stream-{index}")
        paths.append(worktree)
    return paths


@pytest.mark.parametrize("with_trunk", [False, True], ids=["default-trunk", "tracked-trunk"])
@pytest.mark.parametrize("cache_state", ["cold", "warm"])
def test_git_calls_grow_per_repository_not_per_worktree(
    tmp_path: Path, git_calls: GitCalls, cache_state: str, with_trunk: bool
) -> None:
    counts: dict[int, tuple[int, int]] = {}
    listing_counts: dict[int, tuple[int, int, int]] = {}
    for count in (2, 6):
        folder = tmp_path / f"with-{count}"
        paths = _shop_with_merged_worktrees(folder, count, with_trunk=with_trunk)
        terminals = [make_terminal(f"t{index}", cwd=path) for index, path in enumerate(paths)]
        plugin = _plugin(folder)
        git_calls()
        if cache_state == "warm":
            plugin.contribute(terminals)
            git_calls()
        contribution = plugin.contribute(terminals)
        lines = git_calls()
        assert len(contribution.extras) == count + 1
        # Every worktree is in use: map never reads ignored files, unpushed commits or behind
        # counts (none of its extras needs them).
        assert _ignored_scans(lines) == 0
        assert not any(" rev-list " in f" {line} " for line in lines)
        counts[count] = (_status_calls(lines), len(lines) - _status_calls(lines))
        # worktree ls over the repository as a root, with no session inside.
        listing_facts = CommitFactCache(folder / "cache" / "listing_facts.json")
        if cache_state == "warm":
            inventory([], [paths[0]], commit_facts=listing_facts)
        git_calls()
        listed = inventory([], [paths[0]], commit_facts=listing_facts)
        listing_lines = git_calls()
        scans = _ignored_scans(listing_lines)
        listing_counts[count] = (
            _status_calls(listing_lines),
            scans,
            len(listing_lines) - _status_calls(listing_lines) - scans,
        )
        # Ignored files are read once per otherwise-safe worktree, and for no other (not the
        # main folder): every stream is merged into main, so done, and nothing counts as
        # unpushed, also with release-2 as trunk.
        otherwise_safe = [
            worktree for worktree in listed if worktree.folder_verdict in {"safe", "ask"}
        ]
        assert scans == len(otherwise_safe) == count
        assert all(
            (worktree.precious_ignored is not None) == (worktree in otherwise_safe)
            for worktree in listed
        )
        assert {worktree.trunk_source for worktree in listed} == {
            "tracked" if with_trunk else "default"
        }
        # The new facts are all read: unpushed, behind trunk and the last commit time.
        assert all(
            worktree.unpushed is not None
            and worktree.behind_trunk is not None
            and worktree.last_commit_at is not None
            for worktree in listed
        )

    # One status read per worktree (it is never cached), and the same number of other calls
    # whatever the number of worktrees.
    assert counts[2][0] == 3
    assert counts[6][0] == 7
    assert counts[6][1] == counts[2][1]
    # worktree ls (unpushed and behind trunk for every worktree) grows the same way, plus one
    # ignored-file scan per otherwise-safe worktree.
    assert listing_counts[2][0] == 3
    assert listing_counts[6][0] == 7
    assert listing_counts[6][2] == listing_counts[2][2]


def test_a_second_run_reuses_commit_facts_and_a_new_commit_is_read_afresh(
    tmp_path: Path, git_calls: GitCalls
) -> None:
    shop, worktrees = _shop_with_every_kind(tmp_path)
    terminals = _terminals(worktrees)
    cache_file = tmp_path / "cache" / "commit_facts.json"

    def listed() -> dict[Path, Worktree]:
        found = inventory(
            terminals,
            [],
            patch_ids=PatchIdCache(tmp_path / "cache" / "patch_ids.json"),
            commit_facts=CommitFactCache(cache_file),
        )
        return {worktree.path: worktree for worktree in found}

    git_calls()
    first = listed()
    first_calls = git_calls()
    second = listed()
    second_calls = git_calls()
    commit(worktrees["unmerged"], "more.txt", "more unmerged work")
    after_a_commit = listed()
    squash_merge(shop, "unmerged-work", "unmerged work (squashed)")
    after_a_squash = listed()

    assert second == first
    assert len(second_calls) < len(first_calls)
    assert _status_calls(second_calls) == _status_calls(first_calls)
    assert not any(" merge-base " in f" {line} " for line in second_calls)
    unmerged = worktrees["unmerged"]
    assert (after_a_commit[unmerged].ahead, after_a_commit[unmerged].merged) == (2, False)
    assert (after_a_squash[unmerged].merged, after_a_squash[unmerged].merged_by) == (
        True,
        MergedBy.SQUASH,
    )


def test_worktree_rm_reads_live_and_ignores_the_commit_fact_cache(tmp_path: Path) -> None:
    shop, worktrees = _shop_with_every_kind(tmp_path)
    unmerged = worktrees["unmerged"]
    tip = git(shop, "rev-parse", "refs/heads/unmerged-work").strip()
    main = git(shop, "rev-parse", "refs/heads/main").strip()
    # A cache that says, wrongly, that the unmerged branch is merged into main: read, it would
    # make the branch done and so its folder's commits count as nothing unpushed.
    cache_file = tmp_path / "cache" / "commit_facts.json"
    cache_file.parent.mkdir(parents=True)
    poisoned = {
        "version": 1,
        "merge_bases": {f"{tip} {main}": tip},
        "ancestry": {f"{tip} {main}": True},
        "ahead": {f"{tip} {main}": 0},
        "squash": {f"{tip} refs/heads/main={main}": [True, "squash", "refs/heads/main"]},
    }
    cache_file.write_text(json.dumps(poisoned))
    plugin = WorktreePlugin(Settings(), commit_fact_cache_path=cache_file)
    app = create_app(
        hosts={"fake": lambda: FakeTerminalHost(terminals=[])},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[plugin],
    )

    result = CliRunner().invoke(app, ["worktree", "rm", str(unmerged)], input="y\n")

    assert result.exit_code == 7
    assert "keep: unpushed" in result.stderr
    assert "Unpushed commits: 1" in result.stdout
    assert "unmerged work" in result.stdout
    assert unmerged.is_dir()
    assert json.loads(cache_file.read_text()) == poisoned


def test_folders_are_matched_to_the_repository_git_itself_names(tmp_path: Path) -> None:
    shop, worktrees = _shop_with_every_kind(tmp_path / "code")
    nested = make_repository(worktrees["merged"], "acme-vendor")
    inside_git_folder = shop / ".git" / "refs"
    bare = tmp_path / "acme-shop-bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(shop), str(bare)], check=True)
    outside = tmp_path / "notes"
    outside.mkdir()
    (shop / "docs").mkdir()
    folders = [
        shop / "docs",
        worktrees["unmerged"],
        worktrees["detached"],
        nested,
        inside_git_folder,
        bare,
        outside,
    ]

    found = [
        discover_repositories([make_terminal("t1", cwd=folder)], [], live_only=False)
        for folder in folders
    ]

    expected = [worktree_git.common_dir(folder) for folder in folders]
    assert found == [[common] if common is not None else [] for common in expected]


@pytest.mark.parametrize(
    "section, entry",
    [
        ("merge_bases", 7),
        ("ancestry", "yes"),
        ("ahead", True),
        ("ahead", "1"),
        ("squash", [True, "copied", None]),
        ("squash", "merged"),
    ],
    ids=[
        "number-base",
        "text-ancestry",
        "boolean-count",
        "text-count",
        "unknown-kind",
        "bare-text",
    ],
)
def test_a_wrong_typed_commit_fact_is_read_again_from_git(
    tmp_path: Path, section: str, entry: object
) -> None:
    shop, worktrees = _shop_with_every_kind(tmp_path)
    unmerged = worktrees["unmerged"]
    tip = git(shop, "rev-parse", "refs/heads/unmerged-work").strip()
    main = git(shop, "rev-parse", "refs/heads/main").strip()
    key = f"{tip} refs/heads/main={main}" if section == "squash" else f"{tip} {main}"
    cache_file = tmp_path / "commit_facts.json"
    cache_file.write_text(json.dumps({"version": 1, section: {key: entry}}))

    found = inventory([make_terminal("t1", cwd=shop)], [], commit_facts=CommitFactCache(cache_file))

    listed = {worktree.path: worktree for worktree in found}[unmerged]
    assert (listed.ahead, listed.merged, listed.merged_by) == (1, False, None)


def test_a_shallow_repository_keeps_no_commit_facts(tmp_path: Path) -> None:
    shop, _worktrees = _shop_with_every_kind(tmp_path / "code")
    shallow = tmp_path / "acme-shop-shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{shop}", str(shallow)], check=True
    )
    add_worktree(shallow.resolve(), "acme-shop-shallow-work", "shallow-work")
    cache_file = tmp_path / "commit_facts.json"
    cache = CommitFactCache(cache_file)

    inventory([make_terminal("t1", cwd=shallow)], [], commit_facts=cache)

    assert not cache_file.exists()


def _commit_id(number: int) -> str:
    return f"{number:040x}"


def _no_git(*arguments: object) -> None:
    raise AssertionError(f"git was asked: {arguments}")


def test_a_fresh_cache_answers_from_its_file_without_asking_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tip, base, found = _commit_id(1), _commit_id(2), _commit_id(3)
    cache_file = tmp_path / "commit_facts.json"
    cache_file.write_text(json.dumps({"version": 1, "merge_bases": {f"{tip} {base}": found}}))
    monkeypatch.setattr(worktree_git, "merge_base", _no_git)

    assert CommitFactCache(cache_file).merge_base(tmp_path, tip, base) == found


def test_facts_recorded_from_several_threads_are_all_saved(tmp_path: Path) -> None:
    cache_file = tmp_path / "commit_facts.json"
    cache = CommitFactCache(cache_file)
    base = _commit_id(0)
    threads = [
        threading.Thread(
            target=cache.record_ahead, args=(tmp_path, _commit_id(number), [base], number)
        )
        for number in range(1, 21)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    cache.save()

    saved = json.loads(cache_file.read_text())["ahead"]
    assert saved == {f"{_commit_id(number)} {base}": number for number in range(1, 21)}


def test_a_save_keeps_the_facts_another_process_saved_meanwhile(tmp_path: Path) -> None:
    cache_file = tmp_path / "commit_facts.json"
    base = _commit_id(0)
    long_running = CommitFactCache(cache_file)
    long_running.record_ahead(tmp_path, _commit_id(1), [base], 1)
    other = CommitFactCache(cache_file)
    other.record_ahead(tmp_path, _commit_id(2), [base], 2)
    other.save()

    long_running.save()

    assert json.loads(cache_file.read_text())["ahead"] == {
        f"{_commit_id(1)} {base}": 1,
        f"{_commit_id(2)} {base}": 2,
    }


def test_the_cache_file_never_stays_above_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commit_facts, "COMMIT_FACT_CACHE_LIMIT", 3)
    cache_file = tmp_path / "commit_facts.json"
    cache = CommitFactCache(cache_file)
    base = _commit_id(0)
    for number in range(1, 6):
        cache.record_ahead(tmp_path, _commit_id(number), [base], number)

    cache.save()

    assert json.loads(cache_file.read_text())["ahead"] == {
        f"{_commit_id(number)} {base}": number for number in range(3, 6)
    }
