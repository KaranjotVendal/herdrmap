from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import time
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
    commit,
    git,
    make_repository,
    push_branch,
    track,
)

from herdrmap.core.exit_codes import ExitCode
from herdrmap.core.models import Settings, Terminal
from herdrmap.frontend.app import create_app
from herdrmap.plugins.worktrees import cli, fetch
from herdrmap.plugins.worktrees.models import Worktree
from herdrmap.plugins.worktrees.plugin import WorktreePlugin
from herdrmap.plugins.worktrees.render import repository_hints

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
        ([], Settings(), False),
        (["--fetch"], Settings(), True),
        ([], Settings(worktree_fetch=True), True),
        (["--no-fetch"], Settings(worktree_fetch=True), False),
        (["--fetch"], Settings(worktree_fetch=False), True),
    ],
    ids=["default", "fetch-flag", "setting-on", "flag-wins-over-on", "flag-wins-over-off"],
)
def test_ls_fetches_a_squash_made_on_the_remote_only_on_request(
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
    assert any("done (squash)" in line for line in table) is fetches
    # Only origin/main moved: no tag, no other branch, no local branch.
    assert git(shop, "tag").split() == []
    assert "origin/release" not in git(shop, "branch", "-r")
    assert git(shop, "rev-parse", "main") == local_main


def test_a_successful_fetch_removes_the_freshness_line(tmp_path: Path, shop: Path) -> None:
    add_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]

    without_fetch = _text_lines(_run(tmp_path, terminals, ["worktree", "ls"]))
    with_fetch = _text_lines(_run(tmp_path, terminals, ["worktree", "ls", "--fetch"]))

    assert (
        "acme-shop: never checked against origin/main here (run herdrmap worktree ls --fetch)"
        in without_fetch
    )
    assert not any("checked against" in line or "fetch failed" in line for line in with_fetch)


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

    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", "--fetch"]))[shop]
    lines = _text_lines(_run(tmp_path, terminals, ["worktree", "ls", "--fetch"]))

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
        # The freshness line stays for a repository whose fetch failed, also on the second
        # run: a failed fetch is not recorded and writes no FETCH_HEAD.
        assert any("never checked against origin/main here" in line for line in lines)


def test_a_failed_fetch_leaves_the_user_s_fetch_head_as_it_was(tmp_path: Path, shop: Path) -> None:
    _unreachable_remote(tmp_path, shop)
    fetch_head = shop / ".git" / "FETCH_HEAD"
    fetch_head.write_text(_FETCH_HEAD_LINE)
    fetched_at = time.time() - 10 * _DAY_SECONDS - 60
    os.utime(fetch_head, (fetched_at, fetched_at))

    lines = _text_lines(
        _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--fetch"])
    )

    assert fetch_head.read_text() == _FETCH_HEAD_LINE
    assert fetch_head.stat().st_mtime == pytest.approx(fetched_at)
    assert any("acme-shop: last fetched 10d ago" in line for line in lines)
    assert not (tmp_path / "fetches.json").exists()


def test_a_successful_fetch_is_recorded_by_herdrmap_not_in_fetch_head(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    terminals = [make_terminal("t1", cwd=shop)]

    first = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", "--fetch"]))[shop]
    second = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", "--fetch"]))[shop]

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

    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json", "--fetch"]))[shop]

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

    listed = _listed(
        _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json", "--fetch"])
    )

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

    listed = _listed(
        _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json", "--fetch"])
    )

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
        (["worktree", "rm", "{feature}", "--no-fetch"], "n\n"),
        (["worktree", "ls"], ""),
        (["worktree", "ls", "--no-fetch"], ""),
    ],
    ids=["map", "show", "worktree-rm-no-fetch", "ls", "ls-no-fetch"],
)
def test_nothing_fetches_unless_asked_or_removing(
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
    "fetched_minutes_ago, expected",
    [
        (1, (None, "recent", None)),
        (60, (True, None, "squash")),
    ],
    ids=["recent", "older"],
)
def test_a_repository_fetched_in_the_last_minutes_is_not_fetched_again(
    tmp_path: Path,
    shop: Path,
    fetched_minutes_ago: int,
    expected: tuple[bool | None, str | None, str | None],
) -> None:
    feature = _squashed_on_the_remote(tmp_path, shop)
    fetch_head = shop / ".git" / "FETCH_HEAD"
    fetch_head.write_text(_FETCH_HEAD_LINE)
    fetched_at = time.time() - fetched_minutes_ago * 60
    os.utime(fetch_head, (fetched_at, fetched_at))

    listed = _listed(
        _run(tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json", "--fetch"])
    )[feature]

    assert (listed["fetched"], listed["fetch_skipped"], listed["merged_by"]) == expected
    assert listed["fetch_error"] is None


@pytest.mark.parametrize(
    "on_a_terminal, arguments, shown",
    [
        (True, ["--fetch", "--json"], True),
        (False, ["--fetch"], False),
        (True, [], False),
        (True, ["--fetch", "--recent"], False),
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


_HOUR_SECONDS = 3600
_NARROW_FETCH_OPTIONS = [
    "fetch",
    "--no-tags",
    "--no-recurse-submodules",
    "--no-prune",
    "--no-write-fetch-head",
    "--no-auto-maintenance",
    "--no-write-commit-graph",
    "--refmap=",
    "origin",
]


def _write_fetch_record(tmp_path: Path, common: Path, fetched_at: float) -> None:
    (tmp_path / "fetches.json").write_text(
        json.dumps({"version": 1, "fetched": {str(common): fetched_at}})
    )


def _write_fetch_head(common: Path, fetched_at: float) -> None:
    fetch_head = common / "FETCH_HEAD"
    fetch_head.write_text(_FETCH_HEAD_LINE)
    os.utime(fetch_head, (fetched_at, fetched_at))


@pytest.mark.parametrize(
    "record_seconds_ago, fetch_head_seconds_ago, expected",
    [
        (3 * _HOUR_SECONDS + 60, None, "checked against origin/main 3h ago"),
        (3 * _HOUR_SECONDS, 10 * 60, None),
        (10 * 60, 3 * _DAY_SECONDS, None),
        (5 * _DAY_SECONDS, 2 * _DAY_SECONDS + 60, "last fetched 2d ago"),
        (None, 2 * _DAY_SECONDS + 60, "last fetched 2d ago"),
        (None, None, "never checked against origin/main here"),
    ],
    ids=[
        "old-record",
        "newer-fetch-head",
        "newer-record",
        "older-record-older-fetch-head",
        "old-fetch-head",
        "never",
    ],
)
def test_the_freshness_line_uses_the_newer_of_the_record_and_fetch_head(
    tmp_path: Path,
    shop: Path,
    record_seconds_ago: int | None,
    fetch_head_seconds_ago: int | None,
    expected: str | None,
) -> None:
    add_origin(shop, tmp_path)
    common = shop / ".git"
    now = time.time()
    if record_seconds_ago is not None:
        _write_fetch_record(tmp_path, common, now - record_seconds_ago)
    if fetch_head_seconds_ago is not None:
        _write_fetch_head(common, now - fetch_head_seconds_ago)
    terminals = [make_terminal("t1", cwd=shop)]

    lines = _text_lines(_run(tmp_path, terminals, ["worktree", "ls"]))
    listed = _listed(_run(tmp_path, terminals, ["worktree", "ls", "--json"]))[shop]

    freshness = [line for line in lines if line.endswith("(run herdrmap worktree ls --fetch)")]
    assert freshness == (
        [f"acme-shop: {expected} (run herdrmap worktree ls --fetch)"] if expected else []
    )
    ages = [age for age in (record_seconds_ago, fetch_head_seconds_ago) if age is not None]
    last_fetched = listed["last_fetched"]
    if not ages:
        assert last_fetched is None
    else:
        assert isinstance(last_fetched, str)
        assert datetime.fromisoformat(last_fetched).timestamp() == pytest.approx(now - min(ages))
    # Where the time came from is for the text only.
    assert "last_fetch_recorded" not in listed


def _listed_worktree(
    *,
    has_remote: bool,
    compared_to: str,
    last_fetched: datetime | None,
    last_fetch_recorded: bool,
) -> Worktree:
    return Worktree(
        repo="acme-shop",
        common_dir=Path("/home/dev/acme-shop/.git"),
        path=Path("/home/dev/acme-shop"),
        branch="main",
        head=None,
        is_main=True,
        missing=False,
        uncommitted=0,
        default_branch="main",
        compared_to=compared_to,
        ahead=0,
        merged=True,
        merged_by=None,
        owner=None,
        orphan=False,
        has_remote=has_remote,
        last_fetched=last_fetched,
        last_fetch_recorded=last_fetch_recorded,
    )


_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


_FETCH_SUGGESTION = "(run herdrmap worktree ls --fetch)"
_GIT_FETCH_SUGGESTION = "(run: git -C /home/dev/acme-shop fetch)"


@pytest.mark.parametrize(
    "has_remote, compared_to, age, recorded, expected",
    [
        (True, "origin/main", timedelta(minutes=59), True, None),
        (
            True,
            "origin/main",
            timedelta(minutes=90),
            True,
            f"checked against origin/main 1h ago {_FETCH_SUGGESTION}",
        ),
        (
            True,
            "origin/main",
            timedelta(hours=23, minutes=59),
            True,
            f"checked against origin/main 23h ago {_FETCH_SUGGESTION}",
        ),
        (
            True,
            "origin/main",
            timedelta(days=9, hours=5),
            False,
            f"last fetched 9d ago {_FETCH_SUGGESTION}",
        ),
        (
            True,
            "origin/main",
            None,
            False,
            f"never checked against origin/main here {_FETCH_SUGGESTION}",
        ),
        (True, "main", timedelta(hours=3), True, f"last fetched 3h ago {_GIT_FETCH_SUGGESTION}"),
        (True, "main", None, False, f"never fetched {_GIT_FETCH_SUGGESTION}"),
        (False, "main", None, False, None),
        (False, "main", timedelta(days=9), False, None),
    ],
    ids=[
        "fresh",
        "hours",
        "almost-a-day",
        "days-from-fetch-head",
        "never",
        "local-comparison",
        "local-comparison-never",
        "no-remote",
        "no-remote-old",
    ],
)
def test_the_freshness_line_gives_a_human_age_and_advice_that_clears_it(
    has_remote: bool,
    compared_to: str,
    age: timedelta | None,
    recorded: bool,
    expected: str | None,
) -> None:
    worktree = _listed_worktree(
        has_remote=has_remote,
        compared_to=compared_to,
        last_fetched=_NOW - age if age is not None else None,
        last_fetch_recorded=recorded,
    )

    hints = repository_hints([worktree], _NOW)

    assert hints == ([f"acme-shop: {expected}"] if expected else [])


def _always_refused_main(tmp_path: Path, shop: Path) -> tuple[Path, list[Terminal]]:
    return shop, [make_terminal("t1", cwd=shop)]


def _always_refused_live_session(tmp_path: Path, shop: Path) -> tuple[Path, list[Terminal]]:
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    return feature, [make_terminal("t1", cwd=feature)]


def _always_refused_missing(tmp_path: Path, shop: Path) -> tuple[Path, list[Terminal]]:
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    shutil.rmtree(feature)
    return feature, [make_terminal("t1", cwd=shop)]


def _always_refused_not_found(tmp_path: Path, shop: Path) -> tuple[Path, list[Terminal]]:
    folder = tmp_path / "not-a-worktree"
    folder.mkdir()
    return folder, [make_terminal("t1", cwd=shop)]


@pytest.mark.parametrize(
    "prepare, exit_code",
    [
        (_always_refused_main, ExitCode.ALWAYS_REFUSED),
        (_always_refused_live_session, ExitCode.ALWAYS_REFUSED),
        (_always_refused_missing, ExitCode.ALREADY_GONE),
        (_always_refused_not_found, ExitCode.NOT_FOUND),
    ],
    ids=["main-worktree", "live-session", "already-gone", "not-found"],
)
def test_rm_does_not_fetch_when_the_removal_is_refused_anyway(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[Path, Path], tuple[Path, list[Terminal]]],
    exit_code: ExitCode,
) -> None:
    add_origin(shop, tmp_path)
    path, terminals = prepare(tmp_path, shop)
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")

    result = _run(tmp_path, terminals, ["worktree", "rm", str(path), "--yes"])

    assert result.exit_code == exit_code, result.output
    assert _captured(captures, "arguments") == []
    assert "Refreshing" not in result.stderr


def _merged_on_the_remote(tmp_path: Path, shop: Path) -> Path:
    # A feature pushed (with its upstream set) to the bare origin, then merged into main with
    # a merge commit by a teammate's clone: only a fetch shows the shop it is merged.
    origin = add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(feature, "checkout-one.txt", "checkout one")
    git(feature, "push", "-q", "-u", "origin", "checkout")
    teammate = tmp_path / "teammate"
    git(tmp_path, "clone", "-q", str(origin), str(teammate))
    git(teammate, "config", "user.name", "Teammate")
    git(teammate, "config", "user.email", "teammate@example.com")
    git(teammate, "merge", "-q", "--no-ff", "-m", "Merge checkout", "origin/checkout")
    git(teammate, "push", "-q", "origin", "main")
    return feature


def _advanced_elsewhere(tmp_path: Path) -> Path:
    # Another repository whose origin's main moved on since it last fetched.
    cart = make_repository(tmp_path / "cart", "acme-cart")
    origin = add_origin(cart, tmp_path / "cart")
    teammate = tmp_path / "cart-teammate"
    git(tmp_path, "clone", "-q", str(origin), str(teammate))
    git(teammate, "config", "user.name", "Teammate")
    git(teammate, "config", "user.email", "teammate@example.com")
    commit(teammate, "cart.txt", "cart")
    git(teammate, "push", "-q", "origin", "main")
    return cart


def _recorded(tmp_path: Path) -> set[str]:
    record_file = tmp_path / "fetches.json"
    if not record_file.exists():
        return set()
    return set(json.loads(record_file.read_text())["fetched"])


@pytest.mark.parametrize(
    "options, refreshed, branch_message",
    [
        ([], True, "Branch checkout deleted (merged)."),
        (["--no-fetch"], False, "Branch checkout kept: it is not merged."),
    ],
    ids=["refreshes-first", "no-fetch"],
)
def test_rm_refreshes_only_its_own_repository_before_deciding(
    tmp_path: Path, shop: Path, options: list[str], refreshed: bool, branch_message: str
) -> None:
    # The branch is pushed, so its clean folder goes either way; only the refresh shows it
    # merged, and so whether its branch goes too.
    feature = _merged_on_the_remote(tmp_path, shop)
    cart = _advanced_elsewhere(tmp_path)
    shop_origin_main = git(shop, "rev-parse", "origin/main")
    cart_origin_main = git(cart, "rev-parse", "origin/main")
    terminals = [make_terminal("t1", cwd=shop), make_terminal("t2", cwd=cart)]

    result = _run(tmp_path, terminals, ["worktree", "rm", str(feature), "--yes", *options])

    assert result.exit_code == 0, result.output
    assert not feature.exists()
    assert "Worktree removed." in result.stdout
    assert branch_message in result.stdout
    assert (git(shop, "rev-parse", "origin/main") != shop_origin_main) is refreshed
    assert git(cart, "rev-parse", "origin/main") == cart_origin_main
    assert _recorded(tmp_path) == ({str(shop / ".git")} if refreshed else set())
    assert "could not refresh" not in result.stderr


def test_rm_fetches_the_default_branch_and_the_upstream_narrowly_even_when_recent(
    tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(feature, "checkout-one.txt", "checkout one")
    git(feature, "push", "-q", "-u", "origin", "checkout")
    _write_fetch_head(shop / ".git", time.time() - 60)
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")
    monkeypatch.setattr(cli, "stderr_is_terminal", lambda: True)

    result = _run(
        tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "rm", str(feature)], answer="n\n"
    )

    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    assert "Refreshing acme-shop from origin (up to 20s)..." in result.stderr.splitlines()
    assert "Refreshing" not in result.stdout
    commands = [path.read_text().splitlines() for path in _captured(captures, "arguments")]
    assert sorted(commands) == [
        ["--git-dir", str(shop / ".git"), *_NARROW_FETCH_OPTIONS, refspec]
        for refspec in (
            "+refs/heads/checkout:refs/remotes/origin/checkout",
            "+refs/heads/main:refs/remotes/origin/main",
        )
    ]
    for environment_file in _captured(captures, "env"):
        environment = environment_file.read_text().splitlines()
        assert "GIT_TERMINAL_PROMPT=0" in environment
        assert f"GIT_SSH_COMMAND={fetch.DEFAULT_SSH_COMMAND}" in environment


@pytest.mark.parametrize("command", ["ls", "rm"])
@pytest.mark.parametrize(
    "trackers, refspecs",
    [
        (
            2,
            [
                "+refs/heads/main:refs/remotes/origin/main",
                "+refs/heads/release-2:refs/remotes/origin/release-2",
            ],
        ),
        (1, ["+refs/heads/main:refs/remotes/origin/main"]),
    ],
    ids=["trunk-differs", "trunk-is-the-default-branch"],
)
def test_the_fetch_adds_the_trunk_only_when_it_is_not_the_default_branch(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    trackers: int,
    refspecs: list[str],
) -> None:
    add_origin(shop, tmp_path)
    push_branch(shop, "release-2", 2)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    for number in range(trackers):
        track(shop, f"stream-{number}", "origin/release-2")
    captures = _stand_in_git(tmp_path, monkeypatch, "exit 0")
    arguments = (
        ["worktree", "ls", "--json", "--fetch"]
        if command == "ls"
        else ["worktree", "rm", str(feature)]
    )

    result = _run(tmp_path, [make_terminal("t1", cwd=shop)], arguments, answer="n\n")

    assert result.exception is None or isinstance(result.exception, SystemExit), result.output
    commands = [path.read_text().splitlines() for path in _captured(captures, "arguments")]
    # The trunk has its own fetch, after the default branch's.
    assert sorted(commands) == sorted(
        ["--git-dir", str(shop / ".git"), *_NARROW_FETCH_OPTIONS, refspec] for refspec in refspecs
    )


@pytest.mark.parametrize("command", ["ls", "rm"])
def test_a_trunk_deleted_on_the_remote_does_not_fail_the_fetch(
    tmp_path: Path, shop: Path, command: str
) -> None:
    origin = add_origin(shop, tmp_path)
    push_branch(shop, "release-2", 2)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    track(shop, "stream-0", "origin/release-2")
    track(shop, "stream-1", "origin/release-2")
    git(origin, "branch", "-q", "-D", "release-2")
    arguments = (
        ["worktree", "ls", "--json", "--fetch"]
        if command == "ls"
        else ["worktree", "rm", str(feature), "--yes"]
    )

    result = _run(tmp_path, [make_terminal("t1", cwd=shop)], arguments)

    assert result.exit_code == 0, result.output
    if command == "ls":
        listed = _listed(result)[shop]
        assert (listed["fetched"], listed["fetch_error"], listed["trunk"]) == (
            True,
            None,
            "release-2",
        )
    else:
        assert not feature.exists()
    assert result.stderr == ""
    assert _recorded(tmp_path) == {str(shop / ".git")}


def test_a_configured_remote_trunk_is_fetched_before_it_exists_here(
    tmp_path: Path, shop: Path
) -> None:
    add_origin(shop, tmp_path)
    git(shop, "push", "-q", "origin", "main:release-4")
    git(shop, "update-ref", "-d", "refs/remotes/origin/release-4")
    settings = Settings(worktree_trunks={shop: "origin/release-4"})

    result = _run(
        tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "ls", "--json", "--fetch"], settings
    )

    listed = _listed(result)[shop]
    assert (listed["trunk"], listed["trunk_source"], listed["trunk_compared_to"]) == (
        "release-4",
        "setting",
        "origin/release-4",
    )
    assert result.stderr == ""


def _unreachable_for_rm(tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    _unreachable_remote(tmp_path, shop)
    return "does not appear to be a git repository"


def _hanging_for_rm(tmp_path: Path, shop: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    add_origin(shop, tmp_path)
    monkeypatch.setattr(fetch, "FETCH_TIMEOUT_SECONDS", 1.0)
    _stand_in_git(tmp_path, monkeypatch, _hanging(tmp_path / "captures"))
    return "timed out after 1s"


@pytest.mark.parametrize(
    "prepare", [_unreachable_for_rm, _hanging_for_rm], ids=["unreachable", "hanging"]
)
def test_a_failed_refresh_says_so_and_rm_decides_on_local_data(
    tmp_path: Path,
    shop: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare: Callable[[Path, Path, pytest.MonkeyPatch], str],
) -> None:
    reason = prepare(tmp_path, shop, monkeypatch)
    worktree = add_worktree(shop, "acme-shop-merged", "merged-work")
    commit(worktree, "merged.txt", "merged work")
    git(shop, "merge", "-q", "--ff-only", "merged-work")

    result = _run(
        tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "rm", str(worktree), "--yes"]
    )

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    [note] = result.stderr.splitlines()
    assert note.startswith("could not refresh acme-shop from origin: ")
    assert reason in note
    assert note.endswith("; deciding on local data")
    assert _recorded(tmp_path) == set()


def test_an_upstream_branch_gone_from_the_remote_is_not_a_failed_refresh(
    tmp_path: Path, shop: Path
) -> None:
    origin = add_origin(shop, tmp_path)
    feature = add_worktree(shop, "acme-shop-checkout", "checkout")
    commit(feature, "checkout-one.txt", "checkout one")
    git(feature, "push", "-q", "-u", "origin", "checkout")
    git(shop, "merge", "-q", "--ff-only", "checkout")
    git(shop, "push", "-q", "origin", "main")
    git(origin, "branch", "-q", "-D", "checkout")

    result = _run(
        tmp_path, [make_terminal("t1", cwd=shop)], ["worktree", "rm", str(feature), "--yes"]
    )

    assert result.exit_code == 0, result.output
    assert not feature.exists()
    assert result.stderr == ""
    assert _recorded(tmp_path) == {str(shop / ".git")}


def _stale_worktree(name: str, age: timedelta | None, compared_to: str = "origin/main") -> Worktree:
    worktree = _listed_worktree(
        has_remote=True,
        compared_to=compared_to,
        last_fetched=_NOW - age if age is not None else None,
        last_fetch_recorded=False,
    )
    return worktree.model_copy(
        update={
            "repo": name,
            "common_dir": Path(f"/home/dev/{name}/.git"),
            "path": Path(f"/home/dev/{name}"),
        }
    )


@pytest.mark.parametrize(
    "worktrees, expected",
    [
        ([_stale_worktree("acme-shop", timedelta(minutes=10))], []),
        (
            [
                _stale_worktree("acme-shop", timedelta(minutes=10)),
                _stale_worktree("acme-cart", timedelta(hours=3)),
            ],
            [f"acme-cart: last fetched 3h ago {_FETCH_SUGGESTION}"],
        ),
        (
            [
                _stale_worktree("acme-shop", timedelta(hours=2, minutes=5)),
                _stale_worktree("acme-cart", timedelta(days=3, hours=1)),
                _stale_worktree("acme-search", timedelta(hours=7)),
            ],
            [
                "3 repos last checked 2h+ ago (oldest acme-cart, 3d); run herdrmap worktree ls --fetch"
            ],
        ),
        (
            [
                _stale_worktree("acme-shop", timedelta(hours=2, minutes=5)),
                _stale_worktree("acme-cart", None),
                _stale_worktree("acme-docs", timedelta(days=4), compared_to="main"),
            ],
            [
                "3 repos last checked 2h+ ago (oldest acme-cart, never);"
                " run herdrmap worktree ls --fetch",
                "acme-docs: last fetched 4d ago (run: git -C /home/dev/acme-docs fetch)",
            ],
        ),
    ],
    ids=["none", "one", "several", "several-with-a-git-fetch-only-repo"],
)
def test_stale_repositories_share_one_summary_line(
    worktrees: list[Worktree], expected: list[str]
) -> None:
    assert repository_hints(worktrees, _NOW) == expected
