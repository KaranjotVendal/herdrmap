from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
import typer
from herdrmap_fakes import (
    FakeAttentionSource,
    FakeBranchReader,
    FakeTerminalHost,
    make_terminal,
    map_sessions,
)
from typer.testing import CliRunner, Result

from herdrmap.backend.herd_map import build_map
from herdrmap.backend.links import is_valid_name, is_valid_thread
from herdrmap.backend.project_map import map_projects
from herdrmap.core.errors import HostWriteError
from herdrmap.core.models import AgentStatus, Place, Terminal, TerminalState
from herdrmap.frontend.app import create_app

_SHOP = Path("/home/dev/acme-shop")


def _terminals() -> list[Terminal]:
    return [
        make_terminal("t7", name="acme-lead", place=Place(space="acme-shop"), cwd=_SHOP),
        make_terminal("t48", name="stream-checkout", parent="t7"),
        make_terminal("t50", name="stream-search", parent="t48"),
        make_terminal("t30", name="docs-lead"),
        make_terminal("t31", name="server", agent="node", status=AgentStatus.NONE),
        make_terminal("t32", name="old-stream", state=TerminalState.FINISHED),
    ]


def _invoke(host: FakeTerminalHost, *args: str) -> Result:
    app: typer.Typer = create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
    )
    return CliRunner().invoke(app, list(args))


@pytest.mark.parametrize(
    "args, expected_write",
    [
        (["link", "t30", "--to", "t7"], ("set_links", "t30", "t7", None)),
        (
            ["link", "docs-lead", "--to", "acme-lead", "--thread", "msg_01DOCS"],
            ("set_links", "t30", "t7", "msg_01DOCS"),
        ),
        (["link", "t50", "--to", "t7"], ("set_links", "t50", "t7", None)),
    ],
    ids=["by-address", "by-name-with-thread", "move-to-a-grandparent"],
)
def test_link_records_the_orchestrator_and_thread(
    args: list[str], expected_write: tuple[object, ...]
) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, *args)

    assert result.exit_code == 0, result.output
    assert host.writes == [expected_write]
    assert f"orchestrator {expected_write[2]}" in result.stdout


@pytest.mark.parametrize(
    "session, target, reason",
    [
        ("t7", "t7", "its own orchestrator"),
        ("t7", "t48", "cycle"),
        ("t7", "t50", "cycle"),
        ("t31", "t7", "not a live agent session"),
        ("t30", "t31", "not a live agent session"),
        ("t32", "t7", "not a live agent session"),
    ],
    ids=["itself", "its-child", "its-grandchild", "shell-session", "shell-target", "finished"],
)
def test_link_refuses_cycles_and_sessions_that_are_not_live_agents(
    session: str, target: str, reason: str
) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "link", session, "--to", target)

    assert result.exit_code == 13
    assert reason in result.stderr
    assert host.writes == []


@pytest.mark.parametrize(
    "args, exit_code",
    [
        (["link", "t404", "--to", "t7"], 4),
        (["link", "acme-shop", "--to", "t7"], 4),
        (["link", "t30", "--to", "t7", "--thread", "not-a-thread"], 2),
        (["link", "t30", "--thread", "not-a-thread"], 2),
        (["link", "t404", "--thread", "msg_01A"], 4),
        (["link", "t31", "--thread", "msg_01A"], 13),
        (["link", "t32", "--thread", "msg_01A"], 13),
    ],
    ids=[
        "unknown-session",
        "project-label-is-not-a-session",
        "bad-thread-id",
        "bad-thread-id-without-to",
        "thread-only-unknown-session",
        "thread-only-shell",
        "thread-only-finished",
    ],
)
def test_link_rejects_what_it_cannot_resolve(args: list[str], exit_code: int) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    assert _invoke(host, *args).exit_code == exit_code
    assert host.writes == []


@pytest.mark.parametrize(
    "session, terminal",
    [
        (
            "stream-checkout",
            make_terminal(
                "t48",
                name="stream-checkout",
                parent="t7",
                linked_parent="t30",
                linked_parent_name="docs-lead",
                inbox_thread="msg_01OLD",
            ),
        ),
        ("t7", make_terminal("t7", name="acme-lead", place=Place(space="acme-shop"), cwd=_SHOP)),
    ],
    ids=["stream-with-a-parent-link", "orchestrator"],
)
def test_link_with_only_a_thread_records_the_thread_and_keeps_the_parent_links(
    session: str, terminal: Terminal
) -> None:
    terminals = [
        terminal if existing.address == terminal.address else existing for existing in _terminals()
    ]
    host = FakeTerminalHost(terminals=terminals)

    result = _invoke(host, "link", session, "--thread", "msg_01NEW", "--json")

    assert result.exit_code == 0, result.output
    assert host.writes == [("set_links", terminal.address, None, "msg_01NEW")]
    assert host.recorded_names == [None]
    assert json.loads(result.stdout) == {
        "version": 3,
        "address": terminal.address,
        "parent": None,
        "inbox_thread": "msg_01NEW",
    }


def test_link_with_only_a_thread_says_so() -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "link", "acme-lead", "--thread", "msg_01LEAD")

    assert result.exit_code == 0, result.output
    assert result.stdout == "t7: Inbox thread msg_01LEAD\n"


@pytest.mark.parametrize("extra", [[], ["--json"]], ids=["text", "json"])
def test_link_with_neither_to_nor_thread_is_a_usage_error(extra: list[str]) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "link", "t30", *extra)

    assert result.exit_code == 2
    assert "give --to, --thread or both" in result.stderr
    assert "Invalid value" not in result.stderr
    assert host.writes == []


def test_unlink_clears_the_links_of_any_session() -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "unlink", "server", "--json")

    assert result.exit_code == 0, result.output
    assert host.writes == [("clear_links", "t31")]
    assert json.loads(result.stdout) == {
        "version": 3,
        "address": "t31",
        "parent": None,
        "inbox_thread": None,
    }


@pytest.mark.parametrize(
    "args, expected_write",
    [
        (
            ["start", "stream-docs", "--under", "t7", "--", "claude"],
            ("start", "stream-docs", "t7", _SHOP, ("claude",), None),
        ),
        (
            [
                "start",
                "stream-docs",
                "--under",
                "acme-lead",
                "--cwd",
                "/home/dev/docs",
                "--thread",
                "msg_01DOCS",
                "--",
                "claude",
                "--model",
                "opus",
            ],
            (
                "start",
                "stream-docs",
                "t7",
                Path("/home/dev/docs"),
                ("claude", "--model", "opus"),
                "msg_01DOCS",
            ),
        ),
    ],
    ids=["default-folder", "folder-thread-and-arguments"],
)
def test_start_runs_the_command_under_the_orchestrator(
    args: list[str], expected_write: tuple[object, ...]
) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, *args)

    assert result.exit_code == 0, result.output
    assert host.writes == [expected_write]
    assert result.stdout == "t99\n"


def test_start_json_names_the_new_address() -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "start", "stream-docs", "--under", "t7", "--json", "--", "claude")

    document = json.loads(result.stdout)
    assert (document["version"], document["address"]) == (3, "t99")


@pytest.mark.parametrize(
    "name, valid",
    [
        ("stream-docs", True),
        ("a", True),
        ("x" * 32, True),
        ("snake_case_9", True),
        ("", False),
        ("x" * 33, False),
        ("Stream-Docs", False),
        ("stream docs", False),
        ("stream.docs", False),
    ],
)
def test_start_checks_the_name(name: str, valid: bool) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "start", name, "--under", "t7", "--", "claude")

    assert (result.exit_code == 0) is valid
    if not valid:
        assert result.exit_code == 2
        assert host.writes == []


def test_start_under_a_shell_is_refused() -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "start", "stream-docs", "--under", "t31", "--", "claude")

    assert result.exit_code == 13
    assert host.writes == []


@pytest.mark.parametrize(
    "args",
    [
        ["link", "t30", "--to", "t7"],
        ["unlink", "t30"],
        ["start", "stream-docs", "--under", "t7", "--", "claude"],
    ],
    ids=["link", "unlink", "start"],
)
def test_a_host_write_failure_exits_12(args: list[str]) -> None:
    host = FakeTerminalHost(terminals=_terminals(), write_error=HostWriteError("label refused"))

    result = _invoke(host, *args)

    assert result.exit_code == 12
    assert result.stderr == "herdrmap: label refused\n"


def test_a_linked_thread_beats_the_workset_line(tmp_path: Path) -> None:
    shop = tmp_path / "acme-shop"
    workset = shop / "docs" / "streams" / "checkout" / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text("## Goal\nShip it.\n\nInbox thread: msg_01WORKSET\n")
    terminals = [
        make_terminal("t7", cwd=shop),
        make_terminal(
            "t48", name="stream-checkout", cwd=shop, parent="t7", inbox_thread="msg_01LINKED"
        ),
        make_terminal("t49", name="stream-checkout-copy", cwd=shop, parent="t7"),
    ]

    sessions = build_map(terminals, FakeBranchReader(), include_other=False).projects[0].sessions

    linked = sessions[1]
    assert (linked.inbox_thread, linked.inbox_folder, linked.goal) == (
        "msg_01LINKED",
        str(shop),
        "Ship it.",
    )


@pytest.mark.parametrize(
    "linked_parent_terminal, expected_parent",
    [
        (make_terminal("t7", name="acme-lead"), "t7"),
        (None, "t30"),
        (make_terminal("t7", state=TerminalState.FINISHED), "t30"),
        (make_terminal("t7", agent="zsh", status=AgentStatus.NONE), "t30"),
    ],
    ids=[
        "live-agent-link-wins",
        "linked-parent-gone",
        "linked-parent-finished",
        "linked-parent-a-shell",
    ],
)
def test_a_link_wins_over_the_hosts_parent_only_while_its_target_is_a_live_agent(
    linked_parent_terminal: Terminal | None, expected_parent: str
) -> None:
    terminals = [
        make_terminal("t30", name="docs-lead"),
        make_terminal("t48", name="stream-checkout", parent="t30", linked_parent="t7"),
    ]
    if linked_parent_terminal is not None:
        terminals.append(linked_parent_terminal)

    assert map_projects(terminals)["t48"].parent == expected_parent


def test_relinking_without_a_thread_keeps_and_reports_the_stored_thread() -> None:
    terminals = _terminals()
    terminals[3] = make_terminal("t30", name="docs-lead", inbox_thread="msg_01KEPT")
    host = FakeTerminalHost(terminals=terminals)

    result = _invoke(host, "link", "t30", "--to", "t7", "--json")

    assert host.writes == [("set_links", "t30", "t7", None)]
    assert json.loads(result.stdout)["inbox_thread"] == "msg_01KEPT"


def test_unlink_is_refused_when_the_hosts_parent_sits_under_the_session() -> None:
    # t7 is linked under t30 while hc says its parent is t50, and t50 is linked under t7's
    # stream t48: unlinking t7 would make t7 -> t50 -> t48 -> t7.
    host = FakeTerminalHost(
        terminals=[
            make_terminal("t30", name="docs-lead"),
            make_terminal("t7", name="acme-lead", parent="t50", linked_parent="t30"),
            make_terminal("t48", name="stream-checkout", parent="t7"),
            make_terminal("t50", name="stream-search", linked_parent="t48"),
        ]
    )

    result = _invoke(host, "unlink", "t7")

    assert result.exit_code == 13
    assert "t50" in result.stderr
    assert host.writes == []


@pytest.mark.parametrize(
    "args, expected",
    [
        (["link", "stream-checkout", "--to", "t7"], ("ok", "t48")),
        (["unlink", "stream-checkout"], ("exit", 5)),
    ],
    ids=["link-prefers-the-live-agent", "unlink-matches-every-session"],
)
def test_names_resolve_to_live_agent_sessions_for_link_only(
    args: list[str], expected: tuple[str, object]
) -> None:
    terminals = [
        *_terminals(),
        make_terminal("t40", name="stream-checkout", state=TerminalState.FINISHED),
    ]
    host = FakeTerminalHost(terminals=terminals)

    result = _invoke(host, *args)

    if expected[0] == "ok":
        assert result.exit_code == 0, result.output
        assert host.writes[0][1] == expected[1]
    else:
        assert result.exit_code == expected[1]


@pytest.mark.parametrize(
    "cwd, expected",
    [
        ("/srv/acme-shop", ("ok", Path("/srv/acme-shop"))),
        ("srv/acme-shop", ("usage", None)),
        ("~/acme-shop", ("usage", None)),
    ],
    ids=["absolute-passed-through", "relative-rejected", "home-rejected"],
)
def test_start_cwd_for_a_remote_orchestrator(cwd: str, expected: tuple[str, Path | None]) -> None:
    host = FakeTerminalHost(
        terminals=[
            make_terminal(
                "build-box/t7", name="box-lead", machine="build-box", cwd=Path("/srv/acme-shop")
            )
        ]
    )

    result = _invoke(
        host, "start", "stream-build", "--under", "build-box/t7", "--cwd", cwd, "--", "claude"
    )

    if expected[0] == "ok":
        assert result.exit_code == 0, result.output
        assert host.writes[0][3] == expected[1]
    else:
        assert result.exit_code == 2
        assert host.writes == []


def test_start_cwd_for_a_local_orchestrator_is_expanded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(
        host, "start", "stream-docs", "--under", "t7", "--cwd", "~/docs", "--", "claude"
    )

    assert result.exit_code == 0, result.output
    assert host.writes[0][3] == tmp_path / "docs"


@pytest.mark.parametrize(
    "root_machine, own_machine, expected_folder",
    [
        (None, None, "/home/dev/acme-shop"),
        ("build-box", None, "/home/dev/acme-shop-checkout"),
        ("build-box", "build-box", None),
    ],
    ids=["root-folder-first", "own-folder-when-the-root-is-remote", "both-remote"],
)
def test_a_linked_threads_folder_follows_the_workset_order(
    root_machine: str | None, own_machine: str | None, expected_folder: str | None
) -> None:
    root_address = "t7" if root_machine is None else f"{root_machine}/t7"
    own_address = "t48" if own_machine is None else f"{own_machine}/t48"
    terminals = [
        make_terminal(root_address, cwd=Path("/home/dev/acme-shop"), machine=root_machine),
        make_terminal(
            own_address,
            name="stream-checkout",
            cwd=Path("/home/dev/acme-shop-checkout"),
            machine=own_machine,
            parent=root_address,
            inbox_thread="msg_01LINKED",
        ),
    ]

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))[
        own_address
    ]

    assert (stream.inbox_thread, stream.inbox_folder) == ("msg_01LINKED", expected_folder)


@pytest.mark.parametrize(
    "check, value",
    [(is_valid_name, "stream-docs\n"), (is_valid_thread, "msg_01A\n")],
    ids=["name", "thread"],
)
def test_a_trailing_newline_is_not_valid(check: Callable[[str], bool], value: str) -> None:
    assert check(value) is False
    assert check(value.rstrip("\n")) is True


@pytest.mark.parametrize(
    "flags, outlives",
    [([], True), (["--end-with-orchestrator"], False)],
    ids=["outlives-by-default", "end-with-orchestrator"],
)
def test_start_outlives_the_orchestrator_unless_asked_to_end_with_it(
    flags: list[str], outlives: bool
) -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(
        host, "start", "stream-docs", "--under", "t7", *flags, "--json", "--", "claude"
    )

    assert result.exit_code == 0, result.output
    assert host.outlive_parent == [outlives]
    assert json.loads(result.stdout)["outlives_orchestrator"] is outlives


@pytest.mark.parametrize(
    "command, command_tail",
    [
        (["link", "t30", "--to"], []),
        (["start", "stream-docs", "--under"], ["--", "claude"]),
    ],
    ids=["link", "start"],
)
@pytest.mark.parametrize(
    "orchestrator, others, expected_name",
    [
        (make_terminal("t7", name="acme-lead"), [], "acme-lead"),
        (make_terminal("t7"), [], None),
        (
            make_terminal("t7", name="acme-lead"),
            [make_terminal("t33", name="acme-lead", agent="zsh", status=AgentStatus.NONE)],
            None,
        ),
        (
            make_terminal("t7", name="acme-lead"),
            [make_terminal("t33", name="acme-lead", state=TerminalState.FINISHED)],
            "acme-lead",
        ),
        (
            make_terminal("t7", name="acme-lead"),
            [make_terminal("build-box/t7", name="acme-lead", machine="build-box")],
            None,
        ),
        (make_terminal("t7", name="t30"), [], None),
        (
            make_terminal("build-box/t7", name="box-lead", machine="build-box"),
            [make_terminal("t33", name="box-lead")],
            None,
        ),
        (make_terminal("build-box/t7", name="box-lead", machine="build-box"), [], "box-lead"),
    ],
    ids=[
        "unique-name",
        "no-name",
        "name-shared-with-a-live-shell",
        "a-finished-namesake-does-not-count",
        "name-shared-with-another-machines-session",
        "name-is-another-terminals-address",
        "remote-name-shared-with-a-local-session",
        "unique-remote-name",
    ],
)
def test_the_orchestrator_is_recorded_by_name_only_when_the_name_picks_it_out(
    command: list[str],
    command_tail: list[str],
    orchestrator: Terminal,
    others: list[Terminal],
    expected_name: str | None,
) -> None:
    host = FakeTerminalHost(
        terminals=[orchestrator, make_terminal("t30", name="docs-lead"), *others]
    )

    result = _invoke(host, *command, orchestrator.address, *command_tail)

    assert result.exit_code == 0, result.output
    assert host.writes[0][2] == orchestrator.address
    assert host.recorded_names == [expected_name]


def test_start_does_not_record_by_name_a_stream_named_like_its_orchestrator() -> None:
    host = FakeTerminalHost(terminals=_terminals())

    result = _invoke(host, "start", "acme-lead", "--under", "t7", "--", "claude")

    assert result.exit_code == 0, result.output
    assert host.recorded_names == [None]
