from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
import typer
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner, Result

from herdrmap.core.errors import HostError
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    FolderProblem,
    Place,
    Terminal,
    TerminalState,
)
from herdrmap.frontend.app import create_app
from herdrmap.utils.config import ATTENTION_ENV, HOST_ENV

_SHOP = Path("/home/dev/acme-shop")
# A folder outside git under "acme-shop-worktrees": it counts toward the acme-shop project.
_CHECKOUT = Path("/home/dev/acme-shop-worktrees/checkout")
_TERMINALS = [
    make_terminal("t7", name="acme-lead", place=Place(space="acme-shop", tab="1"), cwd=_SHOP),
    make_terminal(
        "t48",
        name="stream-checkout",
        cwd=_CHECKOUT,
        status=AgentStatus.WORKING,
        parent="t7",
    ),
    make_terminal(
        "build-box/t3",
        name="stream-build",
        cwd=Path("/srv/acme-build"),
        machine="build-box",
        parent="t48",
    ),
    make_terminal("t30", name="docs-site", cwd=Path("/home/dev/docs-site"), agent="pi"),
    make_terminal("t31", name="server", cwd=_SHOP, agent="node", status=AgentStatus.NONE),
    make_terminal("t32", name="old-stream", cwd=_SHOP, state=TerminalState.FINISHED, parent="t7"),
]
_BRANCHES = {_SHOP: "main", _CHECKOUT: "checkout-flow"}

runner = CliRunner()


def _app(host: FakeTerminalHost) -> typer.Typer:
    return create_app(
        hosts={"fake": lambda: host, "broken": lambda: FakeTerminalHost(error=HostError("down"))},
        default_host="fake",
        branch_reader=FakeBranchReader(branches=_BRANCHES),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
    )


def _invoke(*args: str, terminals: list[Terminal] | None = None) -> Result:
    host = FakeTerminalHost(terminals=_TERMINALS if terminals is None else terminals)
    return runner.invoke(_app(host), ["--host", "fake", *args])


def test_map_prints_a_tree_per_project_then_standalone_sessions() -> None:
    result = _invoke("map")

    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "acme-shop",
        "  t7            acme-lead        claude-code  idle     main",
        "    t48         stream-checkout  claude-code  working  checkout-flow",
        "",
        "acme-build  under stream-checkout",
        "  build-box/t3  stream-build     claude-code  idle     -",
        "",
        "standalone",
        "  t30           docs-site        pi           idle     -",
    ]


def test_map_all_adds_the_other_terminals_finished_ones_included() -> None:
    result = _invoke("map", "--all")

    assert [line.split() for line in result.stdout.splitlines()[-3:]] == [
        ["other"],
        ["t31", "server", "node", "none", "-"],
        ["t32", "old-stream", "claude-code", "finished", "-"],
    ]


@pytest.mark.parametrize(
    "args, expected_other", [(["map", "--json"], []), (["map", "--json", "--all"], ["t31", "t32"])]
)
def test_map_json_has_a_version_and_the_documented_shape(
    args: list[str], expected_other: list[str]
) -> None:
    document = json.loads(_invoke(*args).stdout)

    assert document["version"] == 3
    assert set(document) == {"version", "home_bases", "projects", "standalone", "other"}
    assert document["home_bases"] == []
    project, remote_project = document["projects"]
    assert (project["label"], project["root"], project["folder"], project["machine"]) == (
        "acme-shop",
        "t7",
        "/home/dev/acme-shop",
        None,
    )
    assert [session["address"] for session in project["sessions"]] == ["t7", "t48"]
    assert (remote_project["label"], remote_project["machine"], remote_project["folder"]) == (
        "acme-build",
        "build-box",
        "/srv/acme-build",
    )
    [remote_stream] = remote_project["sessions"]
    assert (remote_stream["parent"], remote_stream["depth"]) == ("t48", 0)
    assert project["sessions"][1]["role"] == "stream"
    assert project["sessions"][1]["branch"] == "checkout-flow"
    assert [session["address"] for session in document["standalone"]] == ["t30"]
    assert [session["address"] for session in document["other"]] == expected_other


@pytest.mark.parametrize(
    "selector, expected_kind, expected_key",
    [
        ("acme-shop", "project", "acme-shop"),
        ("t48", "session", "t48"),
        ("stream-build", "session", "build-box/t3"),
        ("t31", "session", "t31"),
        ("t32", "session", "t32"),
    ],
    ids=["project-label", "address", "exact-name", "non-agent-address", "finished-address"],
)
def test_show_finds_a_project_label_an_address_or_an_exact_name(
    selector: str, expected_kind: str, expected_key: str
) -> None:
    result = _invoke("show", selector, "--json")

    document = json.loads(result.stdout)
    assert result.exit_code == 0
    assert document["version"] == 3
    assert document["kind"] == expected_kind
    found = (
        document["project"]["label"]
        if expected_kind == "project"
        else document["session"]["address"]
    )
    assert found == expected_key


_SAME_PATH_ON_TWO_MACHINES = [
    make_terminal("t1", cwd=Path("/home/dev/acme-shop")),
    make_terminal("t2", cwd=Path("/home/dev/acme-shop"), parent="t1"),
    make_terminal("build-box/t3", cwd=Path("/home/dev/acme-shop"), machine="build-box"),
    make_terminal(
        "build-box/t4", cwd=Path("/home/dev/acme-shop"), machine="build-box", parent="build-box/t3"
    ),
    make_terminal("t5", cwd=Path("/srv/acme-shop")),
    make_terminal("t6", cwd=Path("/srv/acme-shop"), parent="t5"),
]


@pytest.mark.parametrize(
    "selector, expected_root",
    [
        ("/srv/acme-shop", "t5"),
        ("build-box:/home/dev/acme-shop", "build-box/t3"),
    ],
    ids=["local-folder", "machine-and-folder"],
)
def test_show_picks_a_project_with_a_shared_label_by_its_folder(
    selector: str, expected_root: str
) -> None:
    result = _invoke("show", selector, "--json", terminals=_SAME_PATH_ON_TWO_MACHINES)

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert (document["kind"], document["project"]["root"]) == ("project", expected_root)


def test_show_names_the_project_of_a_session() -> None:
    result = _invoke("show", "t48")

    assert result.exit_code == 0
    assert "  project: acme-shop" in result.stdout.splitlines()
    assert "  parent: t7" in result.stdout.splitlines()


def test_show_of_an_unknown_selector_exits_4() -> None:
    result = _invoke("show", "no-such-thing")

    assert result.exit_code == 4
    assert result.stdout == ""
    assert "no-such-thing" in result.stderr


@pytest.mark.parametrize(
    "selector, terminals, expected_candidates",
    [
        (
            "acme-shop",
            [
                make_terminal("t1", cwd=Path("/home/dev/acme-shop")),
                make_terminal("t2", cwd=Path("/home/dev/acme-shop"), parent="t1"),
                make_terminal("t3", cwd=Path("/srv/acme-shop")),
                make_terminal("t4", cwd=Path("/srv/acme-shop"), parent="t3"),
            ],
            [
                "acme-shop (root t1, folder /home/dev/acme-shop)",
                "acme-shop (root t3, folder /srv/acme-shop)",
            ],
        ),
        (
            "/home/dev/acme-shop",
            _SAME_PATH_ON_TWO_MACHINES,
            [
                "acme-shop (root t1, folder /home/dev/acme-shop)",
                "acme-shop (root build-box/t3, folder build-box:/home/dev/acme-shop)",
            ],
        ),
        (
            "stream-checkout",
            [
                make_terminal("t1", name="stream-checkout"),
                make_terminal("t2", name="stream-checkout", state=TerminalState.FINISHED),
            ],
            ["t1 (stream-checkout)", "t2 (stream-checkout)"],
        ),
    ],
    ids=["project-label", "folder-on-two-machines", "session-name"],
)
def test_show_of_an_ambiguous_selector_exits_5_and_lists_the_candidates(
    selector: str, terminals: list[Terminal], expected_candidates: list[str]
) -> None:
    result = _invoke("show", selector, terminals=terminals)

    assert result.exit_code == 5
    assert result.stdout == ""
    assert all(candidate in result.stderr for candidate in expected_candidates)


@pytest.mark.parametrize("args", [["map"], ["show", "t7"]])
def test_a_host_failure_exits_3_without_a_traceback(args: list[str]) -> None:
    result = runner.invoke(_app(FakeTerminalHost()), ["--host", "broken", *args])

    assert result.exit_code == 3
    assert result.stderr == "herdrmap: down\n"
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_an_unknown_host_is_a_usage_error() -> None:
    result = runner.invoke(_app(FakeTerminalHost()), ["--host", "nope", "map"])

    assert result.exit_code == 2
    assert "unknown host 'nope'" in result.stderr


def test_the_host_can_come_from_the_environment() -> None:
    result = runner.invoke(_app(FakeTerminalHost()), ["map"], env={HOST_ENV: "broken"})

    assert result.exit_code == 3


def test_page_once_prints_a_snapshot_page_with_the_graph() -> None:
    result = _invoke("page", "--once")

    assert result.exit_code == 0
    assert result.stdout.startswith("<!doctype html>")
    assert '"live": false' in result.stdout
    assert '"title":"stream-checkout"' in result.stdout


def test_page_once_on_a_host_failure_exits_3() -> None:
    result = runner.invoke(_app(FakeTerminalHost()), ["--host", "broken", "page", "--once"])

    assert result.exit_code == 3
    assert result.stderr == "herdrmap: down\n"


@pytest.mark.parametrize(
    "args, env",
    [
        (["page", "--once", "--attention", "nope"], {}),
        (["page", "--once"], {ATTENTION_ENV: "nope"}),
    ],
    ids=["option", "environment"],
)
def test_an_unknown_attention_source_is_a_usage_error(args: list[str], env: dict[str, str]) -> None:
    result = runner.invoke(_app(FakeTerminalHost()), ["--host", "fake", *args], env=env)

    assert result.exit_code == 2
    assert "unknown attention source 'nope'" in result.stderr


def test_page_on_a_port_in_use_exits_6() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]

        result = _invoke("page", "--port", str(port))

    assert result.exit_code == 6
    assert f"127.0.0.1:{port}" in result.stderr


_INBOX_ATTENTION = {"msg_01A": Attention(open_questions=2, actions=0)}
_NEEDS_YOU_TERMINALS = [
    make_terminal(
        "t7",
        name="acme-lead",
        place=Place(space="acme-shop"),
        cwd=_SHOP,
        status=AgentStatus.BLOCKED,
    ),
    make_terminal(
        "t48", name="stream-checkout", cwd=_CHECKOUT, parent="t7", inbox_thread="msg_01A"
    ),
    make_terminal("t60", name="checkout-view", cwd=_SHOP, view_of="stream-checkout"),
]


def _invoke_with(
    *args: str,
    terminals: list[Terminal],
    problems: dict[Path, FolderProblem] | None = None,
) -> Result:
    app = create_app(
        hosts={"fake": lambda: FakeTerminalHost(terminals=terminals)},
        default_host="fake",
        branch_reader=FakeBranchReader(branches=_BRANCHES, problems=problems or {}),
        attention_sources={
            "inbox": lambda: FakeAttentionSource(attention=_INBOX_ATTENTION),
            "none": FakeAttentionSource,
        },
        default_attention_source="inbox",
    )
    return runner.invoke(app, ["--host", "fake", *args])


def test_map_marks_the_sessions_that_need_you_and_lists_views_under_other() -> None:
    result = _invoke_with("map", "--all", terminals=_NEEDS_YOU_TERMINALS)

    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "acme-shop",
        "  t7     acme-lead        claude-code  blocked, needs you             main",
        "    t48  stream-checkout  claude-code  idle, needs you (2 questions)  checkout-flow",
        "",
        "other",
        "  t60    checkout-view    claude-code  idle                           -              view of stream-checkout",
    ]


@pytest.mark.parametrize(
    "attention, expected_needs_you, expected_attention",
    [
        ("inbox", "open_question", {"open_questions": 2, "actions": 0}),
        ("none", None, None),
    ],
    ids=["attention-read", "attention-off"],
)
def test_map_json_carries_attention_needs_you_and_views(
    attention: str, expected_needs_you: str | None, expected_attention: dict[str, int] | None
) -> None:
    result = _invoke_with(
        "map", "--json", "--all", "--attention", attention, terminals=_NEEDS_YOU_TERMINALS
    )

    document = json.loads(result.stdout)
    orchestrator, stream = document["projects"][0]["sessions"]
    assert (orchestrator["needs_you"], orchestrator["attention"]) == ("blocked", None)
    assert (stream["needs_you"], stream["attention"]) == (expected_needs_you, expected_attention)
    [view] = document["other"]
    assert (view["role"], view["view_of"], view["needs_you"]) == ("view", "stream-checkout", None)


def test_show_prints_the_inbox_thread_and_its_attention() -> None:
    result = _invoke_with("show", "t48", terminals=_NEEDS_YOU_TERMINALS)

    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert "  inbox thread: msg_01A" in lines
    assert "  attention: 2 open questions, 0 actions" in lines
    assert "  needs you: open question" in lines


_LINKED_LEAD_TERMINALS = [
    make_terminal(
        "t7", name="acme-lead", place=Place(space="acme-shop"), cwd=_SHOP, inbox_thread="msg_01A"
    ),
    make_terminal("t48", name="stream-checkout", cwd=_CHECKOUT, parent="t7"),
]


def test_map_marks_an_orchestrator_linked_to_its_own_thread() -> None:
    text = _invoke_with("map", terminals=_LINKED_LEAD_TERMINALS)
    document = json.loads(_invoke_with("map", "--json", terminals=_LINKED_LEAD_TERMINALS).stdout)

    assert "  t7     acme-lead        claude-code  idle, needs you (2 questions)  main" in (
        text.stdout.splitlines()
    )
    orchestrator, stream = document["projects"][0]["sessions"]
    assert (orchestrator["inbox_thread"], orchestrator["needs_you"]) == ("msg_01A", "open_question")
    assert orchestrator["attention"] == {"open_questions": 2, "actions": 0}
    assert (stream["needs_you"], stream["attention"]) == (None, None)


def test_show_reads_an_orchestrators_own_thread() -> None:
    result = _invoke_with("show", "acme-lead", terminals=_LINKED_LEAD_TERMINALS)

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "  inbox thread: msg_01A" in lines
    assert "  needs you: open question" in lines


@pytest.mark.parametrize(
    "args", [["map"], ["map", "--json"], ["show", "t48"]], ids=["map", "map-json", "show"]
)
def test_a_missing_folder_is_a_warning_on_stderr_and_a_json_field(args: list[str]) -> None:
    gone = Path("/home/dev/acme-shop-worktrees/gone")
    terminals = [
        make_terminal("t7", name="acme-lead", place=Place(space="acme-shop"), cwd=_SHOP),
        make_terminal("t48", name="stream-checkout", cwd=gone, parent="t7"),
    ]

    result = _invoke_with(*args, terminals=terminals, problems={gone: FolderProblem.MISSING})

    assert result.exit_code == 0
    assert result.stderr == (
        "herdrmap: warning: t48 (stream-checkout): folder /home/dev/acme-shop-worktrees/gone "
        "no longer exists\n"
    )
    if "--json" in args:
        sessions = json.loads(result.stdout)["projects"][0]["sessions"]
        assert [session["folder_problem"] for session in sessions] == [None, "missing"]


@pytest.mark.parametrize("command", ["map", "show"])
def test_an_unknown_attention_source_on_map_or_show_is_a_usage_error(command: str) -> None:
    args = (
        [command, "--attention", "nope"]
        if command == "map"
        else [command, "t7", "--attention", "nope"]
    )

    result = _invoke_with(*args, terminals=_NEEDS_YOU_TERMINALS)

    assert result.exit_code == 2
    assert "unknown attention source 'nope'" in result.stderr
