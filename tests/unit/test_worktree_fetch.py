from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
import typer
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner, Result
from worktree_repos import add_origin, add_worktree, commit, git, make_repository

from herdrmap.core.models import Settings, Terminal
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import cli, fetch
from herdrmap.plugins.worktrees.plugin import WorktreePlugin

_REAL_GIT = shutil.which("git")
_DAY_SECONDS = 86400
# What a fetch leaves in FETCH_HEAD.
_FETCH_HEAD_LINE = "0123456789abcdef0123456789abcdef01234567\t\tbranch 'main' of /home/dev/origin\n"


def _plugin(tmp_path: Path, settings: Settings | None = None) -> WorktreePlugin:
    return WorktreePlugin(
        settings or Settings(),
        size_cache_path=tmp_path / "sizes.json",
        patch_id_cache_path=tmp_path / "patch_ids.json",
        fetch_record_path=tmp_path / "fetches.json",
    )


def _app(
    terminals: list[Terminal], tmp_path: Path, settings: Settings | None = None
) -> typer.Typer:
    host = FakeTerminalHost(terminals=terminals)
    return create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=[_plugin(tmp_path, settings)],
    )


def _run(
    tmp_path: Path,
    terminals: list[Terminal],
    arguments: list[str],
    settings: Settings | None = None,
    answer: str = "",
) -> Result:
    return CliRunner().invoke(_app(terminals, tmp_path, settings), arguments, input=answer)


def _listed(result: Result) -> dict[Path, dict[str, object]]:
    assert result.exit_code == 0, result.output
    return {Path(worktree["path"]): worktree for worktree in json.loads(result.stdout)["worktrees"]}


def _text_lines(result: Result) -> list[str]:
    assert result.exit_code == 0, result.output
    return result.stdout.splitlines()


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


def _squashed_on_the_remote(tmp_path: Path, shop: Path) -> Path:
    # A feature pushed to the bare origin, then squash-merged (plus a tag and another branch)
    # by a teammate's clone after the shop last fetched: only a fetch brings the squash in.
    origin = add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(feature, "checkout-one.txt", "checkout one")
    commit(feature, "checkout-two.txt", "checkout two")
    git(feature, "push", "-q", "origin", "checkout")
    teammate = tmp_path / "teammate"
    git(tmp_path, "clone", "-q", str(origin), str(teammate))
    git(teammate, "config", "user.name", "Teammate")
    git(teammate, "config", "user.email", "teammate@example.com")
    git(teammate, "merge", "-q", "--squash", "origin/checkout")
    git(teammate, "commit", "-q", "-m", "checkout (squashed)")
    git(teammate, "tag", "v1.0")
    git(teammate, "push", "-q", "origin", "main", "v1.0")
    git(teammate, "push", "-q", "origin", "main:release")
    return feature


@pytest.mark.parametrize(
    "arguments, settings, fetches",
    [
        ([], Settings(), True),
        (["--no-fetch"], Settings(), False),
        ([], Settings(worktree_fetch=False), False),
        (["--fetch"], Settings(worktree_fetch=False), True),
        (["--no-fetch"], Settings(worktree_fetch=True), False),
    ],
    ids=["default", "no-fetch-flag", "setting-off", "flag-wins-over-setting", "flag-wins-over-on"],
)
def test_ls_fetches_a_squash_made_on_the_remote_unless_turned_off(
    tmp_path: Path, shop: Path, arguments: list[str], settings: Settings, fetches: bool
) -> None:
    feature = _squashed_on_the_remote(tmp_path, shop)
    terminals = [make_terminal("t1", cwd=shop)]
    local_main = git(shop, "rev-parse", "main")
    # A run without fetching first, sharing the patch-id cache file: a fetch that moves
    # origin/main must not leave it giving a stale answer.
    before = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", "--no-fetch"]))

    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", *arguments], settings))
    table = _text_lines(_run(tmp_path, terminals, ["worktree", "ls", "--no-fetch"]))

    assert before[feature]["merged"] is False
    expected_merge = ("squash", "origin/main") if fetches else (None, None)
    assert (listed[feature]["merged_by"], listed[feature]["merged_into"]) == expected_merge
    assert listed[feature]["merged"] is fetches
    assert listed[feature]["fetched"] is (True if fetches else None)
    assert listed[feature]["fetch_error"] is None
    assert any("squashed" in line for line in table) is fetches
    # Only origin/main moved: no tag, no other branch, no local branch.
    assert git(shop, "tag").split() == []
    assert "origin/release" not in git(shop, "branch", "-r")
    assert git(shop, "rev-parse", "main") == local_main


def test_a_successful_fetch_removes_the_stale_fetch_hint(tmp_path: Path, shop: Path) -> None:
    add_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]

    without_fetch = _text_lines(_run(tmp_path, terminals, ["worktree", "ls", "--no-fetch"]))
    with_fetch = _text_lines(_run(tmp_path, terminals, ["worktree", "ls"]))

    assert any("never fetched" in line for line in without_fetch)
    assert not any("fetched" in line or "fetch failed" in line for line in with_fetch)


def _no_remote(tmp_path: Path, shop: Path) -> None:
    return None


def _unreachable_remote(tmp_path: Path, shop: Path) -> None:
    add_origin(shop, tmp_path)
    git(shop, "remote", "set-url", "origin", str(tmp_path / "gone" / "origin.git"))


def _remote_never_fetched_into(tmp_path: Path, shop: Path) -> None:
    # A remote with no remote-tracking branch of main: nothing herdrmap would compare with.
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(shop, "remote", "add", "origin", str(origin))


@pytest.mark.parametrize(
    "prepare, fetched, error_part, failure_line",
    [
        (_no_remote, None, None, None),
        (_remote_never_fetched_into, None, None, None),
        (
            _unreachable_remote,
            False,
            "does not appear to be a git repository",
            "acme-shop: fetch failed (",
        ),
    ],
    ids=["no-remote", "no-remote-tracking-branch", "unreachable-remote"],
)
def test_a_repository_that_cannot_be_fetched_is_skipped_or_reported(
    tmp_path: Path,
    shop: Path,
    prepare: Callable[[Path, Path], None],
    fetched: bool | None,
    error_part: str | None,
    failure_line: str | None,
) -> None:
    prepare(tmp_path, shop)
    terminals = [make_terminal("t1", cwd=shop)]

    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json"]))[shop]
    lines = _text_lines(_run(tmp_path, terminals, ["worktree", "ls"]))

    assert lines[0].startswith("REPO")
    assert any(line.startswith("acme-shop  main") for line in lines)
    assert listed["fetched"] is fetched
    error = listed["fetch_error"]
    assert (
        (error is None) if error_part is None else (isinstance(error, str) and error_part in error)
    )
    failures = [line for line in lines if "fetch failed" in line]
    if failure_line is None:
        assert failures == []
    else:
        assert len(failures) == 1
        assert failures[0].startswith(failure_line)
        assert failures[0].endswith("; showing what git already knew")
        # The stale-fetch hint stays for a repository whose fetch failed, also on the second
        # run: a failed fetch is not recorded and writes no FETCH_HEAD.
        assert any("never fetched; run: git -C" in line for line in lines)


def test_a_failed_fetch_leaves_the_user_s_fetch_head_as_it_was(tmp_path: Path, shop: Path) -> None:
    _unreachable_remote(tmp_path, shop)
    fetch_head = shop / ".git" / "FETCH_HEAD"
    fetch_head.write_text(_FETCH_HEAD_LINE)
    fetched_at = time.time() - 10 * _DAY_SECONDS - 60
    os.utime(fetch_head, (fetched_at, fetched_at))

    lines = _text_lines(_run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls"]))

    assert fetch_head.read_text() == _FETCH_HEAD_LINE
    assert fetch_head.stat().st_mtime == pytest.approx(fetched_at)
    assert any("last fetched 10 days ago" in line for line in lines)
    assert not (tmp_path / "fetches.json").exists()


def test_a_successful_fetch_is_recorded_by_herdrmap_not_in_fetch_head(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]

    first = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json"]))[shop]
    second = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json"]))[shop]

    assert not (shop / ".git" / "FETCH_HEAD").exists()
    recorded = json.loads((tmp_path / "fetches.json").read_text())["fetched"]
    assert set(recorded) == {str(shop / ".git")}
    assert (first["fetched"], first["fetch_skipped"]) == (True, None)
    assert (second["fetched"], second["fetch_skipped"]) == (None, "recent")
    assert isinstance(second["last_fetched"], str)
    assert datetime.fromisoformat(second["last_fetched"]).timestamp() == pytest.approx(
        recorded[str(shop / ".git")]
    )


def _stand_in_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_fetch: str) -> Path:
    # A `git` first on PATH that runs `on_fetch` (shell) for a fetch, after recording its
    # arguments and environment in the returned folder, and hands every other call to git.
    captures = tmp_path / "captures"
    captures.mkdir()
    folder = tmp_path / "stand-in-bin"
    folder.mkdir()
    script = folder / "git"
    script.write_text(
        "#!/bin/sh\n"
        'for argument in "$@"; do\n'
        '  if [ "$argument" = fetch ]; then\n'
        f'    env > "{captures}/env-$$"\n'
        f'    printf "%s\\n" "$@" > "{captures}/arguments-$$"\n'
        f"    {on_fetch}\n"
        "  fi\n"
        "done\n"
        f'exec "{_REAL_GIT}" "$@"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return captures


def _hanging(captures: Path) -> str:
    # Starts a child that would outlive the fetch, records its pid, and waits forever.
    return f'sleep 300 & echo $! > "{captures}/sleeper-$$"; wait; exit 0'


def _captured(captures: Path, prefix: str) -> list[Path]:
    return sorted(captures.glob(f"{prefix}-*"))


def _assert_gone(pid_files: list[Path]) -> None:
    assert pid_files
    for pid_file in pid_files:
        pid = int(pid_file.read_text().strip())
        for _attempt in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"process {pid} was left running")


def test_a_hanging_fetch_times_out_and_leaves_no_process(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_origin(shop, tmp_path)
    monkeypatch.setattr(fetch, "FETCH_TIMEOUT_SECONDS", 1.0)
    captures = tmp_path / "captures"
    _stand_in_git(tmp_path, monkeypatch, _hanging(captures))
    terminals = [make_terminal("t1", cwd=shop)]
    started = time.monotonic()

    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json"]))[shop]

    assert time.monotonic() - started < 15
    assert (listed["fetched"], listed["fetch_error"]) == (False, "timed out after 1s")
    _assert_gone(_captured(captures, "sleeper"))


def test_the_fetch_deadline_kills_running_fetches_and_starts_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three repositories that would fetch, one with no remote and one fetched a minute ago,
    # one worker: the first fetch hangs until the deadline, the other two are never started,
    # and only those three are reported.
    repositories: dict[str, Path] = {}
    for name in ("acme-shop", "acme-cart", "acme-search", "acme-docs", "acme-blog"):
        repository = make_repository(tmp_path / name, name)
        if name != "acme-docs":
            add_origin(repository, tmp_path / name)
        repositories[name] = repository / ".git"
    recent_fetch_head = repositories["acme-blog"] / "FETCH_HEAD"
    recent_fetch_head.write_text(_FETCH_HEAD_LINE)
    monkeypatch.setattr(fetch, "FETCH_WORKERS", 1)
    monkeypatch.setattr(fetch, "FETCH_TIMEOUT_SECONDS", 30.0)
    monkeypatch.setattr(fetch, "FETCH_DEADLINE_SECONDS", 4.0)
    captures = tmp_path / "captures"
    _stand_in_git(tmp_path, monkeypatch, _hanging(captures))
    started = time.monotonic()

    outcomes = fetch.fetch_repositories(list(repositories.values()))

    assert time.monotonic() - started < 15
    assert repositories["acme-docs"] not in outcomes
    blog = outcomes[repositories["acme-blog"]]
    assert (blog.fetched, blog.skipped, blog.error) == (None, "recent", None)
    due = [outcomes[repositories[name]] for name in ("acme-shop", "acme-cart", "acme-search")]
    assert [outcome.fetched for outcome in due] == [False] * 3
    assert sorted(str(outcome.error) for outcome in due) == [
        "not started within the 4s limit for fetching",
        "not started within the 4s limit for fetching",
        "stopped at the 4s limit for fetching",
    ]
    assert len(_captured(captures, "arguments")) == 1
    _assert_gone(_captured(captures, "sleeper"))


def test_a_fetch_that_ends_cleanly_leaves_the_helpers_it_started(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Like an ssh ControlPersist master: a helper the fetch leaves running on purpose.
    add_origin(shop, tmp_path)
    captures = tmp_path / "captures"
    _stand_in_git(
        tmp_path,
        monkeypatch,
        f'sleep 30 > /dev/null 2>&1 & echo $! > "{captures}/helper-$$"; exit 0',
    )

    listed = _listed(_run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json"]))

    [helper_file] = _captured(captures, "helper")
    helper = int(helper_file.read_text().strip())
    try:
        assert listed[shop]["fetched"] is True
        os.kill(helper, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(helper, signal.SIGKILL)


def test_the_fetch_is_narrow_and_never_interactive(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_origin(shop, tmp_path)
    monkeypatch.setenv("SSH_ASKPASS", "/home/dev/bin/askpass")
    monkeypatch.setenv("GIT_ASKPASS", "/home/dev/bin/askpass")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")

    listed = _listed(_run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json"]))

    [environment_file] = _captured(captures, "env")
    [arguments_file] = _captured(captures, "arguments")
    environment = dict(
        line.split("=", 1) for line in environment_file.read_text().splitlines() if "=" in line
    )
    assert listed[shop]["fetched"] is True
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_ASKPASS"] == ""
    assert "SSH_ASKPASS" not in environment
    assert environment["GIT_SSH_COMMAND"] == fetch.DEFAULT_SSH_COMMAND
    assert arguments_file.read_text().splitlines() == [
        "--git-dir",
        str(shop / ".git"),
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-prune",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        "--no-write-commit-graph",
        "--refmap=",
        "origin",
        "+refs/heads/main:refs/remotes/origin/main",
    ]


@pytest.mark.parametrize(
    "base, configured, expected",
    [
        ({}, None, fetch.DEFAULT_SSH_COMMAND),
        ({"GIT_SSH_COMMAND": "ssh -i ~/.ssh/acme"}, None, "ssh -i ~/.ssh/acme -o BatchMode=yes"),
        ({}, "/usr/bin/ssh -p 2222", "/usr/bin/ssh -p 2222 -o BatchMode=yes"),
        (
            {"GIT_SSH_COMMAND": "ssh -i ~/.ssh/acme"},
            "ssh -p 2222",
            "ssh -i ~/.ssh/acme -o BatchMode=yes",
        ),
        ({"GIT_SSH_COMMAND": "ssh -o BatchMode=no"}, None, "ssh -o BatchMode=no"),
        ({"GIT_SSH_COMMAND": "plink -batch"}, None, "plink -batch"),
        ({"GIT_SSH_COMMAND": "ssh -i key; echo done"}, None, "ssh -i key; echo done"),
        ({"GIT_SSH": "/home/dev/bin/ssh-wrapper"}, None, None),
    ],
    ids=[
        "none-set",
        "user-ssh",
        "core-ssh-command",
        "environment-wins-over-config",
        "own-batch-mode",
        "not-ssh",
        "shell-code",
        "legacy-git-ssh",
    ],
)
def test_the_ssh_command_keeps_the_user_s_own_and_adds_batch_mode_only_when_safe(
    base: dict[str, str], configured: str | None, expected: str | None
) -> None:
    environment = fetch.fetch_environment(base, configured)

    assert environment.get("GIT_SSH_COMMAND") == expected


@pytest.mark.parametrize(
    "stderr, expected",
    [
        (
            "fatal: could not read Username for 'https://example.com': terminal prompts disabled\n",
            "authentication",
        ),
        (
            "git@example.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n",
            "authentication",
        ),
        ("ssh: Could not resolve hostname build-box: nodename nor servname provided\n", "network"),
        (
            "fatal: unable to access 'https://example.com/': Failed to connect to example.com\n",
            "network",
        ),
        (
            "fatal: couldn't find remote ref refs/heads/main\n",
            "couldn't find remote ref refs/heads/main",
        ),
        ("", "git exited with an error"),
        (
            "error: cannot lock ref 'refs/remotes/origin/main': is at 0123 but expected 4567\n",
            "ref locked (another git process is using it)",
        ),
        (
            "error: unable to create '/home/dev/acme-shop/.git/objects/pack': Permission denied\n",
            "unable to create '/home/dev/acme-shop/.git/objects/pack': Permission denied",
        ),
        ("remote: Permission to acme/shop.git denied to dev.\n", "authentication"),
    ],
    ids=[
        "https-credentials",
        "ssh-key",
        "dns",
        "https-connect",
        "git-message",
        "silent",
        "ref-lock",
        "local-permission",
        "remote-permission",
    ],
)
def test_a_failed_fetch_gets_a_short_reason(stderr: str, expected: str) -> None:
    assert fetch.describe_fetch_error(stderr) == expected


def test_session_contributions_never_fetch(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")

    contribution = _plugin(tmp_path).contribute([make_terminal("t1", cwd=feature)])

    assert "t1" in contribution.badges
    assert _captured(captures, "arguments") == []


@pytest.mark.parametrize(
    "arguments, answer",
    [
        (["map", "--json"], ""),
        (["show", "t1", "--json"], ""),
        (["worktree", "rm", "{feature}"], "n\n"),
        (["worktree", "ls", "--no-fetch"], ""),
    ],
    ids=["map", "show", "worktree-rm", "ls-no-fetch"],
)
def test_only_worktree_ls_fetches(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    answer: str,
) -> None:
    add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")
    command = [argument.replace("{feature}", str(feature)) for argument in arguments]

    result = _run(tmp_path, [make_terminal("t1", cwd=feature)], command, answer=answer)

    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert _captured(captures, "arguments") == []


@pytest.mark.parametrize(
    "fetched_minutes_ago, arguments, expected",
    [
        (1, [], (None, "recent", None)),
        (1, ["--fetch"], (None, "recent", None)),
        (60, [], (True, None, "squash")),
    ],
    ids=["recent", "recent-with-fetch-flag", "older"],
)
def test_a_repository_fetched_in_the_last_minutes_is_not_fetched_again(
    tmp_path: Path,
    shop: Path,
    arguments: list[str],
    fetched_minutes_ago: int,
    expected: tuple[bool | None, str | None, str | None],
) -> None:
    feature = _squashed_on_the_remote(tmp_path, shop)
    fetch_head = shop / ".git" / "FETCH_HEAD"
    fetch_head.write_text(_FETCH_HEAD_LINE)
    fetched_at = time.time() - fetched_minutes_ago * 60
    os.utime(fetch_head, (fetched_at, fetched_at))

    listed = _listed(
        _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json", *arguments])
    )[feature]

    assert (listed["fetched"], listed["fetch_skipped"], listed["merged_by"]) == expected
    assert listed["fetch_error"] is None


@pytest.mark.parametrize(
    "on_a_terminal, arguments, shown",
    [
        (True, ["--json"], True),
        (False, [], False),
        (True, ["--no-fetch"], False),
        (True, ["--recent"], False),
    ],
    ids=["terminal", "not-a-terminal", "not-fetching", "nothing-due"],
)
def test_the_fetch_progress_line_goes_to_a_terminal_s_stderr_only(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    on_a_terminal: bool,
    arguments: list[str],
    shown: bool,
) -> None:
    add_origin(shop, tmp_path)
    if "--recent" in arguments:
        arguments = [argument for argument in arguments if argument != "--recent"]
        (shop / ".git" / "FETCH_HEAD").write_text(_FETCH_HEAD_LINE)
    monkeypatch.setattr(cli, "stderr_is_terminal", lambda: on_a_terminal)

    result = _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", *arguments])

    assert result.exit_code == 0, result.output
    progress = "Fetching 1 repository (up to 60s)..."
    assert (progress in result.stderr) is shown
    assert "Fetching" not in result.stdout
    if "--json" in arguments:
        json.loads(result.stdout)
