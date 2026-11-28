from __future__ import annotations

from pathlib import Path

import pytest
from herdrmap_fakes import make_terminal

from herdrmap.backend.project_map import (
    agent_name,
    agent_program,
    is_agent_session,
    is_live_agent_session,
    map_projects,
)
from herdrmap.core.models import (
    AgentStatus,
    Place,
    ProjectPlace,
    SessionRole,
    Terminal,
    TerminalState,
)

_ORCHESTRATOR = make_terminal(
    "t7", place=Place(space="acme-shop", tab="1"), cwd=Path("/home/dev/acme-shop")
)
_STREAM_SAME_SPACE = make_terminal(
    "t48",
    name="stream-checkout",
    place=Place(space="acme-shop", tab="7"),
    cwd=Path("/home/dev/acme-shop-checkout"),
    parent="t7",
)
# A stream the person moved to its own space: the parent link, not the space, places it.
_STREAM_OTHER_SPACE = make_terminal(
    "t20", name="refund-bug", place=Place(space="refund-bug", tab="diagnosis"), parent="t7"
)
_STANDALONE = make_terminal("t30", name="docs-site", place=Place(space="docs", tab="1"))


def _summary_of(places: dict[str, ProjectPlace]) -> dict[str, tuple[str | None, str, str, str]]:
    return {
        address: (place.parent, place.role.value, place.project, place.project_root)
        for address, place in places.items()
    }


def test_an_orchestrator_and_its_streams_share_its_project() -> None:
    places = map_projects([_ORCHESTRATOR, _STREAM_SAME_SPACE, _STREAM_OTHER_SPACE, _STANDALONE])

    assert _summary_of(places) == {
        "t7": (None, "orchestrator", "acme-shop", "t7"),
        "t48": ("t7", "stream", "acme-shop", "t7"),
        "t20": ("t7", "stream", "acme-shop", "t7"),
        "t30": (None, "standalone", "docs", "t30"),
    }


@pytest.mark.parametrize(
    "parent",
    [
        make_terminal("t7", state=TerminalState.FINISHED),
        make_terminal("t7", agent="zsh", status=AgentStatus.NONE),
        make_terminal("t7", agent="node", status=AgentStatus.NONE),
        None,
    ],
    ids=["finished-parent", "shell-parent", "dev-server-parent", "gone-parent"],
)
def test_a_stream_without_a_live_parent_stands_alone(parent: Terminal | None) -> None:
    orphan = make_terminal("t48", name="stream-checkout", parent="t7")
    terminals = [orphan] if parent is None else [parent, orphan]

    place = map_projects(terminals)["t48"]

    assert place == ProjectPlace(
        parent=None, role=SessionRole.STANDALONE, project="stream-checkout", project_root="t48"
    )


@pytest.mark.parametrize(
    "agent, status, expected",
    [
        ("claude-code", AgentStatus.IDLE, True),
        ("claude", AgentStatus.NONE, True),
        ("pi", AgentStatus.NONE, True),
        ("2.1.325", AgentStatus.WORKING, True),
        ("zsh", AgentStatus.NONE, False),
        ("-zsh", AgentStatus.NONE, False),
        ("/bin/zsh", AgentStatus.NONE, False),
        ("node", AgentStatus.NONE, False),
        ("tail", AgentStatus.NONE, False),
        (None, AgentStatus.NONE, False),
    ],
)
def test_is_agent_session(agent: str | None, status: AgentStatus, expected: bool) -> None:
    assert is_agent_session(make_terminal("t1", agent=agent, status=status)) is expected


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["claude", "--dangerously-skip-permissions", "--resume"], "claude"),
        (["/usr/local/bin/claude"], "claude"),
        (["pi"], "pi"),
        (["claude-code"], "claude-code"),
        (["node", "/opt/agents/bin/claude", "--resume"], "claude"),
        (["node", "--no-warnings", "/opt/lib/node_modules/claude-code/cli.js"], "claude"),
        (["bun", "/opt/lib/node_modules/pi-coding-agent/dist/cli.js"], "pi"),
        (["node", "/opt/acme-shop/server.js"], None),
        (["node", "/opt/acme-shop/cli.js"], None),
        (["node"], None),
        (["zsh", "-l"], None),
        (["vim", "claude"], None),
        (["sh", "-c", "claude --resume"], None),
        (["less", "/opt/lib/node_modules/claude-code/cli.js"], None),
        ([], None),
    ],
    ids=[
        "claude-resumed",
        "full-path",
        "pi",
        "claude-code",
        "node-runs-a-claude-script",
        "node-runs-the-claude-code-entry-point",
        "bun-runs-the-pi-entry-point",
        "node-dev-server",
        "node-other-cli-js",
        "bare-interpreter",
        "shell",
        "editor-mentioning-an-agent",
        "shell-command-string",
        "pager-on-an-entry-point",
        "empty",
    ],
)
def test_agent_program_matches_only_the_program_or_an_interpreters_script(
    argv: list[str], expected: str | None
) -> None:
    assert agent_program(argv) == expected


def test_a_shell_that_resumed_an_agent_is_an_agent_session_named_after_it() -> None:
    # hc names the terminal's program (zsh) and has no status yet; the foreground is claude.
    resumed = make_terminal(
        "t5",
        agent="zsh",
        status=AgentStatus.NONE,
        foreground_argv=["claude", "--dangerously-skip-permissions", "--resume"],
        parent="t7",
    )

    places = map_projects([make_terminal("t7", place=Place(space="acme-shop")), resumed])

    assert is_live_agent_session(resumed)
    assert agent_name(resumed) == "claude"
    assert places["t5"].role is SessionRole.STREAM


@pytest.mark.parametrize(
    "terminal, expected",
    [
        (make_terminal("t1", agent="claude-code", foreground_argv=["zsh"]), "claude-code"),
        (make_terminal("t1", agent="zsh", status=AgentStatus.NONE), "zsh"),
        (
            make_terminal("t1", agent="zsh", status=AgentStatus.NONE, foreground_argv=["pi"]),
            "pi",
        ),
        (
            make_terminal(
                "t1", agent="zsh", status=AgentStatus.WORKING, foreground_argv=["claude"]
            ),
            "claude",
        ),
    ],
    ids=[
        "host-names-an-agent",
        "plain-shell",
        "shell-running-an-agent",
        "shell-running-an-agent-that-reports-a-status",
    ],
)
def test_agent_name(terminal: Terminal, expected: str) -> None:
    assert agent_name(terminal) == expected


def test_a_view_tab_is_never_a_session_a_stream_or_a_parent() -> None:
    # hc reports a view tab as the agent it shows, with that agent's status.
    view = make_terminal(
        "t60",
        agent="claude-code",
        status=AgentStatus.WORKING,
        parent="t7",
        view_of="stream-checkout",
    )
    under_view = make_terminal("t61", name="helper", parent="t60")

    places = map_projects([make_terminal("t7", place=Place(space="acme-shop")), view, under_view])

    assert not is_agent_session(view)
    assert places["t60"].role is SessionRole.VIEW
    assert places["t60"].parent is None
    assert places["t7"].role is SessionRole.STANDALONE
    assert places["t61"].role is SessionRole.STANDALONE


@pytest.mark.parametrize(
    "child",
    [
        make_terminal("t9", agent="node", status=AgentStatus.NONE, parent="t7"),
        make_terminal("t9", agent="zsh", status=AgentStatus.NONE, parent="t7"),
        make_terminal("t9", agent=None, status=AgentStatus.NONE, parent="t7"),
    ],
    ids=["dev-server", "shell", "no-program"],
)
def test_a_non_agent_child_is_never_a_stream_and_never_makes_an_orchestrator(
    child: Terminal,
) -> None:
    places = map_projects([make_terminal("t7", place=Place(space="acme-shop")), child])

    assert places["t7"].role is SessionRole.STANDALONE
    assert places["t9"].role is SessionRole.STANDALONE
    assert places["t9"].parent is None


def test_a_claude_session_that_has_not_reported_yet_is_a_stream() -> None:
    fresh = make_terminal("t9", agent="claude", status=AgentStatus.NONE, parent="t7")

    places = map_projects([make_terminal("t7", place=Place(space="acme-shop")), fresh])

    assert places["t7"].role is SessionRole.ORCHESTRATOR
    assert places["t9"].role is SessionRole.STREAM


def test_a_remote_child_of_a_local_stream_joins_its_project() -> None:
    local_stream = make_terminal("t137", name="build-copy", parent="t1k")
    remote = make_terminal("build-box/t13", name="build", machine="build-box", parent="t137")

    places = map_projects(
        [make_terminal("t1k", place=Place(space="platform", tab="2")), local_stream, remote]
    )

    assert _summary_of(places) == {
        "t1k": (None, "orchestrator", "platform", "t1k"),
        "t137": ("t1k", "stream", "platform", "t1k"),
        "build-box/t13": ("t137", "stream", "platform", "t1k"),
    }


@pytest.mark.parametrize(
    "terminals",
    [
        [make_terminal("t2", parent="t3"), make_terminal("t3", parent="t2")],
        [
            make_terminal("t2", parent="t3"),
            make_terminal("t3", parent="t2"),
            make_terminal("t4", parent="t2"),
        ],
        [make_terminal("t2", parent="t2")],
        [make_terminal("t2", parent="ta"), make_terminal("ta", parent="t2")],
    ],
    ids=["two-cycle", "chain-into-a-cycle", "own-parent", "base-36-number"],
)
def test_a_parent_cycle_is_cut_at_the_terminal_the_host_lists_first(
    terminals: list[Terminal],
) -> None:
    places = map_projects(terminals)

    assert places["t2"].parent is None
    assert {place.project_root for place in places.values()} == {"t2"}


def test_a_cycle_cut_follows_the_host_order_not_text_order() -> None:
    # The host lists t9 before t10 (its natural order), though "t10" < "t9" as text.
    places = map_projects([make_terminal("t9", parent="t10"), make_terminal("t10", parent="t9")])

    assert places["t9"].parent is None
    assert places["t9"].role is SessionRole.ORCHESTRATOR
    assert places["t10"].parent == "t9"


@pytest.mark.parametrize(
    "root, expected",
    [
        (
            make_terminal(
                "t1", name="api", place=Place(space="payments", tab="3"), cwd=Path("/w/api")
            ),
            "payments",
        ),
        (
            make_terminal("t1", name="api", place=Place(space="payments"), cwd=Path("/w/api")),
            "payments",
        ),
        (make_terminal("t1", name="api", place=None, cwd=Path("/w/api-repo")), "api"),
        (make_terminal("t1", name=None, place=None, cwd=Path("/w/api-repo")), "api-repo"),
        (make_terminal("t1", name=None, place=Place(tab="1"), cwd=Path("/")), "t1"),
    ],
    ids=["space", "space-without-tab", "name", "folder", "address"],
)
def test_the_project_label_falls_back_from_space_to_name_to_folder(
    root: Terminal, expected: str
) -> None:
    child = make_terminal("t2", name="child", place=Place(space="elsewhere"), parent="t1")

    places = map_projects([root, child])

    assert places["t2"].project == expected
