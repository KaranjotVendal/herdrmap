from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from herdrmap_fakes import make_terminal
from worktree_repos import add_worktree, commit, git, make_repository

from herdrmap.core.models import Settings, TerminalState
from herdrmap.plugins.worktrees import git as worktree_git
from herdrmap.plugins.worktrees.inventory import inventory, is_orphan
from herdrmap.plugins.worktrees.models import MergedBy, Owner, Worktree
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.render import worktree_table
from herdrmap.plugins.worktrees.sizes import SizeCache
from herdrmap.utils.config import TEXT_COLUMN_MAX_CELLS
from herdrmap.utils.text import ELLIPSIS, display_width


def _by_path(worktrees: list[Worktree]) -> dict[Path, Worktree]:
    return {worktree.path: worktree for worktree in worktrees}


def test_worktrees_are_found_from_live_sessions_and_roots_once_per_repository(
    tmp_path: Path,
) -> None:
    shop = make_repository(tmp_path / "code")
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    blog = make_repository(tmp_path / "code", "acme-blog")
    root_repository = make_repository(tmp_path, "notes")
    finished_only = make_repository(tmp_path / "elsewhere", "old-thing")
    terminals = [
        make_terminal("t1", cwd=shop),
        make_terminal("t2", cwd=feature),
        make_terminal("t3", cwd=finished_only, state=TerminalState.FINISHED),
    ]

    worktrees = inventory(terminals, [tmp_path / "code", root_repository])

    assert [(worktree.repo, worktree.path) for worktree in worktrees] == [
        ("acme-shop", shop),
        ("acme-shop", feature),
        ("acme-blog", blog),
        ("notes", root_repository),
    ]


def test_the_deepest_worktree_owns_a_session_and_owners_are_live_or_gone(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    # A worktree nested inside the main checkout: its sessions belong to it, not to main.
    nested = add_worktree(shop, "acme-shop/.worktrees/checkout", "checkout")
    lonely = add_worktree(shop, "acme-shop-lonely", "lonely")
    terminals = [
        make_terminal("t1", name="acme-lead", cwd=shop),
        make_terminal("t2", name="stream-checkout", cwd=nested, state=TerminalState.FINISHED),
        make_terminal("t3", name="checkout-shell", cwd=nested, agent="zsh"),
    ]

    worktrees = _by_path(inventory(terminals, []))

    assert worktrees[shop].owners == [Owner(address="t1", name="acme-lead", live=True)]
    assert worktrees[nested].owners == [
        Owner(address="t2", name="stream-checkout", live=False),
        Owner(address="t3", name="checkout-shell", live=True),
    ]
    assert worktrees[nested].owner == Owner(address="t3", name="checkout-shell", live=True)
    assert worktrees[lonely].owner is None


def test_dirty_ahead_merged_and_the_main_flag_are_read(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    merged = add_worktree(shop, "acme-shop-merged", "merged-work")
    commit(merged, "merged.txt", "merged work")
    git(shop, "merge", "-q", "--ff-only", "merged-work")
    ahead = add_worktree(shop, "acme-shop-ahead", "ahead-work")
    commit(ahead, "one.txt", "first")
    commit(ahead, "two.txt", "second")
    (ahead / "scratch.txt").write_text("not committed\n")
    (ahead / "one.txt").write_text("changed\n")
    (ahead / ".gitignore").write_text("ignored.log\n")
    (ahead / "ignored.log").write_text("ignored\n")
    detached = add_worktree(shop, "acme-shop-detached", None)

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    summary = {
        path.name: (
            worktree.branch,
            worktree.is_main,
            worktree.uncommitted,
            worktree.ahead,
            worktree.merged,
            worktree.default_branch,
        )
        for path, worktree in worktrees.items()
    }
    assert summary == {
        "acme-shop": ("main", True, 0, 0, True, "main"),
        "acme-shop-merged": ("merged-work", False, 0, 0, True, "main"),
        "acme-shop-ahead": ("ahead-work", False, 3, 2, False, "main"),
        "acme-shop-detached": (None, False, 0, 0, True, "main"),
    }
    assert worktrees[merged].orphan is True
    assert worktrees[detached].orphan is True
    assert worktrees[ahead].orphan is False
    assert worktrees[shop].orphan is False


@pytest.mark.parametrize(
    "is_main, owners, merged, uncommitted, expected",
    [
        (False, [], True, 0, True),
        (False, [Owner(address="t1", name=None, live=False)], True, 0, True),
        (True, [], True, 0, False),
        (False, [Owner(address="t1", name=None, live=True)], True, 0, False),
        (False, [], False, 0, False),
        (False, [], None, 0, False),
        (False, [], True, 2, False),
        (False, [], True, None, False),
    ],
    ids=[
        "merged-clean-unowned",
        "only-a-gone-owner",
        "main-worktree",
        "live-owner",
        "not-merged",
        "merge-unknown",
        "uncommitted-files",
        "status-unknown",
    ],
)
def test_the_orphan_rule(
    is_main: bool, owners: list[Owner], merged: bool | None, uncommitted: int | None, expected: bool
) -> None:
    assert (
        is_orphan(is_main=is_main, owners=owners, merged=merged, uncommitted=uncommitted)
        is expected
    )


def test_sizes_are_cached_for_the_time_to_live(tmp_path: Path) -> None:
    measured: list[Path] = []
    now = [1000.0]

    def measure(folder: Path) -> int:
        measured.append(folder)
        return 2048

    cache = SizeCache(
        tmp_path / "cache" / "sizes.json", ttl=3600, measure=measure, clock=lambda: now[0]
    )
    folder = tmp_path / "acme-shop"

    first = cache.sizes([folder])
    now[0] += 1800
    second = cache.sizes([folder])
    now[0] += 3600
    third = cache.sizes([folder])

    assert first == second == third == {folder: 2048}
    assert measured == [folder, folder]
    assert json.loads((tmp_path / "cache" / "sizes.json").read_text())[str(folder)]["kib"] == 2048


def _stand_in_gh(folder: Path, branch: str, heads: list[str]) -> Path:
    # Answers `gh pr list --head <branch> --state merged --json number,headRefOid --limit 20`
    # with one merged pull request per head commit.
    script = folder / "gh"
    pull_requests = json.dumps(
        [{"number": number, "headRefOid": head} for number, head in enumerate(heads, start=1)]
    )
    script.write_text(
        "#!/bin/sh\n"
        '[ "$1 $2 $3 $5 $6 $7 $8" = "pr list --head --state merged --json number,headRefOid" ]'
        " || exit 9\n"
        f'[ "$4" = "{branch}" ] || {{ echo "[]"; exit 0; }}\n'
        f"cat <<'JSON'\n{pull_requests}\nJSON\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _head(folder: Path) -> str:
    return git(folder, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize(
    "history, check_prs, expected",
    [
        ("pull-request-at-tip", False, (False, None)),
        ("pull-request-at-tip", True, (True, MergedBy.PULL_REQUEST)),
        ("tip-behind-pull-request", True, (True, MergedBy.PULL_REQUEST)),
        ("reused-branch-name", True, (False, None)),
        ("no-pull-request", True, (False, None)),
    ],
    ids=[
        "git-only-by-default",
        "merged-pull-request-at-the-tip",
        "tip-older-than-the-merged-head",
        "branch-name-reused-for-new-work",
        "no-merged-pull-request",
    ],
)
def test_check_prs_counts_a_merged_pull_request_only_when_it_holds_the_tip(
    tmp_path: Path, history: str, check_prs: bool, expected: tuple[bool, MergedBy | None]
) -> None:
    shop = make_repository(tmp_path / "code")
    squashed = add_worktree(shop, "acme-shop-squashed", "squashed")
    commit(squashed, "squash.txt", "squashed work")
    heads: list[str] = []
    if history == "pull-request-at-tip":
        heads = [_head(squashed)]
    elif history == "tip-behind-pull-request":
        commit(squashed, "later.txt", "later work")
        heads = [_head(squashed)]
        git(squashed, "reset", "-q", "--hard", "HEAD~1")
    elif history == "reused-branch-name":
        heads = [_head(squashed)]
        commit(squashed, "new.txt", "new work on the same branch name")
    gh = _stand_in_gh(tmp_path, "squashed", heads)

    worktrees = _by_path(
        inventory([make_terminal("t1", cwd=shop)], [], check_prs=check_prs, gh_binary=str(gh))
    )

    assert (worktrees[squashed].merged, worktrees[squashed].merged_by) == expected


def test_a_session_gets_its_worktree_as_extras_and_a_badge(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    checkout = add_worktree(shop, "acme-shop-checkout", "checkout")
    (checkout / "draft.txt").write_text("draft\n")
    plugin = WorktreePlugin(Settings())

    contribution = plugin.contribute(
        [
            make_terminal("t1", cwd=shop),
            make_terminal("t2", cwd=checkout),
            make_terminal("t3", cwd=tmp_path),
        ]
    )

    assert set(contribution.extras) == {"t1", "t2"}
    extras = contribution.extras["t2"]
    assert isinstance(extras, dict)
    assert (extras["branch"], extras["uncommitted"], extras["is_main"]) == ("checkout", 1, False)
    assert [
        (badge.label, badge.short, badge.detail, badge.tone.value)
        for badge in contribution.badges["t2"]
    ] == [("checkout \u00b7 1 uncommitted", "checkout", "1 uncommitted", "warn")]
    assert [
        (badge.label, badge.short, badge.detail, badge.tone.value)
        for badge in contribution.badges["t1"]
    ] == [("main \u00b7 clean", "main", "clean", "neutral")]


def test_a_tag_named_like_the_branch_is_never_read_as_the_branch(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    git(shop, "tag", "checkout")
    checkout = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(checkout, "work.txt", "checkout work")

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    assert (worktrees[checkout].ahead, worktrees[checkout].merged) == (1, False)
    assert worktrees[checkout].orphan is False


def test_a_worktree_on_the_default_branch_is_never_an_orphan(tmp_path: Path) -> None:
    shop = make_repository(tmp_path)
    git(shop, "checkout", "-q", "-b", "trunk-work")
    on_main = tmp_path / "acme-shop-main"
    git(shop, "worktree", "add", "-q", str(on_main), "main")

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    worktree = worktrees[on_main.resolve()]
    assert (worktree.merged, worktree.uncommitted, worktree.on_default_branch) == (True, 0, True)
    assert worktree.orphan is False


_TABLE_HEADINGS = ["DIRTY", "UNPUSHED", "VS TRUNK", "LAST COMMIT"]


def _table_cell(table: str, heading: str) -> str:
    # The first row's cell under `heading`, cut at the next heading's position (the table
    # aligns cells under their headings).
    header, row = table.splitlines()[:2]
    start = header.index(heading)
    end = min(header.index(other) for other in _TABLE_HEADINGS if header.index(other) > start)
    return row[start:end].strip()


@pytest.mark.parametrize(
    "failing, also_failing, heading, expected",
    [
        ("uncommitted_count", None, "DIRTY", "?"),
        ("commits_ahead", "ahead_counts", "VS TRUNK", "+? -0"),
    ],
    ids=["uncommitted_count", "commits_ahead"],
)
def test_a_count_git_cannot_read_stays_unknown_and_is_never_an_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    also_failing: str | None,
    heading: str,
    expected: str,
) -> None:
    shop = make_repository(tmp_path)
    merged = add_worktree(shop, "acme-shop-merged", "merged-work")
    add_worktree(shop, "acme-shop-pricing", "pricing")
    for name in (failing, also_failing):
        if name is not None:
            monkeypatch.setattr(worktree_git, name, lambda *arguments: None)

    worktrees = _by_path(inventory([make_terminal("t1", cwd=shop)], []))

    unknown = (
        worktrees[merged].uncommitted if failing == "uncommitted_count" else worktrees[merged].ahead
    )
    assert unknown is None
    assert worktrees[merged].orphan is False
    table = worktree_table([worktrees[merged]], now=datetime.now(tz=UTC))
    assert _table_cell(table, heading) == expected


@pytest.mark.parametrize(
    "entry",
    [
        {"kib": "2048", "measured_at": 1000.0},
        {"kib": 2048, "measured_at": "yesterday"},
        {"kib": True, "measured_at": 1000.0},
        "2048",
        [2048],
    ],
    ids=["text-size", "text-time", "boolean-size", "bare-text", "list"],
)
def test_a_wrong_typed_cache_entry_is_a_miss(tmp_path: Path, entry: object) -> None:
    folder = tmp_path / "acme-shop"
    cache_file = tmp_path / "sizes.json"
    cache_file.write_text(json.dumps({str(folder): entry}))
    cache = SizeCache(cache_file, measure=lambda measured: 512, clock=lambda: 1000.0)

    assert cache.sizes([folder]) == {folder: 512}


def test_session_contributions_are_reused_while_the_worktrees_stay_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = make_repository(tmp_path)
    checkout = add_worktree(shop, "acme-shop-checkout", "checkout")
    status_reads: list[Path] = []
    real_count = worktree_git.uncommitted_count

    def counting(path: Path) -> int | None:
        status_reads.append(path)
        return real_count(path)

    monkeypatch.setattr(worktree_git, "uncommitted_count", counting)
    now = [100.0]
    plugin = WorktreePlugin(Settings(), contribution_ttl=10, clock=lambda: now[0])
    lead = make_terminal("t1", cwd=shop)

    plugin.contribute([lead])
    now[0] += 5
    plugin.contribute([lead, make_terminal("t2", cwd=shop)])
    reads_while_cached = len(status_reads)
    plugin.contribute([lead, make_terminal("t3", cwd=checkout)])
    now[0] += 11
    plugin.contribute([lead])

    assert reads_while_cached == 1
    assert len(status_reads) == 4


def _listed_worktree(path: Path, branch: str) -> Worktree:
    return Worktree(
        repo="acme-shop",
        common_dir=Path("/home/dev/acme-shop/.git"),
        path=path,
        branch=branch,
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
    )


def test_the_worktree_table_is_terminal_safe_cut_and_aligned_by_display_width() -> None:
    worktrees = [
        _listed_worktree(Path("/home/dev/acme-shop-red"), "fix/\x1b[31mred\x1b[0m"),
        _listed_worktree(Path("/home/dev/acme-shop-cjk"), "fix/漢字-🚀"),
        _listed_worktree(Path("/home/dev/acme-shop-long"), "feature/" + "checkout-" * 32),
    ]

    lines = worktree_table(worktrees, now=datetime.now(tz=UTC)).splitlines()

    assert not any(character == "\x1b" for line in lines for character in line)
    assert "fix/\\x1b[31mred\\x1b[0m" in lines[1]
    owner_columns = {display_width(line.partition(" -  ")[0]) for line in lines[1:]}
    assert len(owner_columns) == 1
    long_branch = lines[3].split()[1]
    assert display_width(long_branch) == TEXT_COLUMN_MAX_CELLS
    assert long_branch.endswith(ELLIPSIS)
