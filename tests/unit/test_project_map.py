from __future__ import annotations

import logging
from pathlib import Path

import pytest
from herdrmap_fakes import RecordingHandler, make_terminal

from herdrmap.backend import project_map as project_map_module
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
    ProjectFolder,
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
_SHOP_FOLDER = ProjectFolder(path=Path("/home/dev/acme-shop"))


def _summary_of(
    places: dict[str, ProjectPlace],
) -> dict[str, tuple[str | None, str, str | None, str | None, int]]:
    return {
        address: (
            place.parent,
            place.role.value,
            place.project_label,
            place.project_root,
            place.depth,
        )
        for address, place in places.items()
    }


def _local(path: str) -> ProjectFolder:
    return ProjectFolder(path=Path(path))


def test_an_orchestrator_and_its_streams_share_its_folder_project() -> None:
    # The caller worked out each folder (t48 is a worktree of acme-shop); t20 sits elsewhere.
    folders = {"t7": _SHOP_FOLDER, "t48": _SHOP_FOLDER, "t20": _local("/home/dev/refund-bug")}

    places = map_projects(
        [_ORCHESTRATOR, _STREAM_SAME_SPACE, _STREAM_OTHER_SPACE, _STANDALONE], folders
    )

    assert _summary_of(places) == {
        "t7": (None, "orchestrator", "acme-shop", "t7", 0),
        "t48": ("t7", "stream", "acme-shop", "t7", 1),
        "t20": ("t7", "stream", "refund-bug", "t20", 0),
        "t30": (None, "standalone", None, None, 0),
    }
    assert places["t48"].project == _SHOP_FOLDER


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

    assert place == ProjectPlace(parent=None, role=SessionRole.STANDALONE, coordinator="t48")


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


def test_a_remote_child_of_a_local_stream_is_a_top_of_its_own_machines_project() -> None:
    # The same path on another machine is another folder.
    platform = Path("/home/dev/platform")
    local_stream = make_terminal("t137", name="build-copy", cwd=platform, parent="t1k")
    remote = make_terminal(
        "build-box/t13", name="build", cwd=platform, machine="build-box", parent="t137"
    )

    places = map_projects([make_terminal("t1k", cwd=platform), local_stream, remote])

    assert _summary_of(places) == {
        "t1k": (None, "orchestrator", "platform", "t1k", 0),
        "t137": ("t1k", "stream", "platform", "t1k", 1),
        "build-box/t13": ("t137", "stream", "platform", "build-box/t13", 0),
    }
    assert places["build-box/t13"].project == ProjectFolder(machine="build-box", path=platform)
    assert places["build-box/t13"].coordinator == "t1k"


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
    assert {place.coordinator for place in places.values()} == {"t2"}


def test_a_cycle_cut_follows_the_host_order_not_text_order() -> None:
    # The host lists t9 before t10 (its natural order), though "t10" < "t9" as text.
    places = map_projects([make_terminal("t9", parent="t10"), make_terminal("t10", parent="t9")])

    assert places["t9"].parent is None
    assert places["t9"].role is SessionRole.ORCHESTRATOR
    assert places["t10"].parent == "t9"


def test_the_project_label_is_the_folder_name_not_the_space() -> None:
    root = make_terminal("t1", name="api", place=Place(space="payments"), cwd=Path("/w/api-repo"))
    child = make_terminal(
        "t2", place=Place(space="elsewhere"), cwd=Path("/w/api-repo"), parent="t1"
    )

    places = map_projects([root, child])

    assert (places["t2"].project_label, places["t2"].project_root) == ("api-repo", "t1")


_LEAD_FOLDER = Path("/home/dev/lead")
_API_FOLDER = Path("/home/dev/acme-api")
_SHOP_PATH = Path("/home/dev/acme-shop")


def _home_base_terminals() -> list[Terminal]:
    # A marked home base starting two marked orchestrators in other folders, each with a stream.
    return [
        make_terminal("t1", name="lead", cwd=_LEAD_FOLDER, marked_orchestrator=True),
        make_terminal(
            "t2", name="shop-lead", cwd=_SHOP_PATH, parent="t1", marked_orchestrator=True
        ),
        make_terminal("t3", name="stream-checkout", cwd=_SHOP_PATH, parent="t2"),
        make_terminal(
            "t4", name="api-lead", cwd=_API_FOLDER, parent="t1", marked_orchestrator=True
        ),
        make_terminal("t5", name="stream-auth", cwd=_API_FOLDER, parent="t4"),
    ]


def test_a_home_base_is_in_no_project_and_its_orchestrators_lead_their_folders() -> None:
    places = map_projects(_home_base_terminals())

    assert _summary_of(places) == {
        "t1": (None, "home_base", None, None, 0),
        "t2": ("t1", "orchestrator", "acme-shop", "t2", 0),
        "t3": ("t2", "stream", "acme-shop", "t2", 1),
        "t4": ("t1", "orchestrator", "acme-api", "t4", 0),
        "t5": ("t4", "stream", "acme-api", "t4", 1),
    }
    assert places["t3"].coordinator == "t2"


@pytest.mark.parametrize(
    "terminals, address, expected_role, in_a_project",
    [
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1", marked_orchestrator=True),
            ],
            "t2",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1"),
            ],
            "t1",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1"),
                make_terminal("t3", cwd=_API_FOLDER, parent="t1"),
            ],
            "t1",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1", marked_orchestrator=True),
            ],
            "t1",
            SessionRole.HOME_BASE,
            False,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1", marked_orchestrator=True),
                make_terminal("t3", cwd=_API_FOLDER, parent="t1"),
                make_terminal("t4", cwd=_LEAD_FOLDER, parent="t1"),
            ],
            "t1",
            SessionRole.HOME_BASE,
            False,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1"),
                make_terminal("t3", cwd=_LEAD_FOLDER, parent="t1"),
            ],
            "t1",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        (
            [make_terminal("t1", cwd=_LEAD_FOLDER, marked_orchestrator=True)],
            "t1",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        (
            [
                make_terminal("t1", cwd=_LEAD_FOLDER),
                make_terminal("t2", cwd=_SHOP_PATH, parent="t1"),
            ],
            "t1",
            SessionRole.ORCHESTRATOR,
            True,
        ),
        ([make_terminal("t1", cwd=_LEAD_FOLDER)], "t1", SessionRole.STANDALONE, False),
    ],
    ids=[
        "marked-with-a-parent",
        "marked-with-one-unmarked-child-in-another-repo",
        "marked-with-unmarked-children-all-in-other-repos",
        "marked-with-a-marked-child",
        "marked-with-a-marked-child-and-unmarked-children",
        "marked-with-a-child-in-its-own-folder",
        "marked-without-children",
        "unmarked-top-with-children",
        "lone-session",
    ],
)
def test_roles(
    terminals: list[Terminal], address: str, expected_role: SessionRole, in_a_project: bool
) -> None:
    place = map_projects(terminals)[address]

    assert place.role is expected_role
    assert (place.project is not None) is in_a_project


def test_a_one_off_a_home_base_started_is_standalone_with_its_parent_kept() -> None:
    terminals = [
        *_home_base_terminals(),
        make_terminal("t6", cwd=Path("/home/dev/scratch-one"), parent="t1"),
        make_terminal("t7", cwd=_SHOP_PATH, parent="t1"),
        make_terminal("t8", cwd=Path("/home/dev/notes"), parent="t1"),
        make_terminal("t9", cwd=Path("/home/dev/notes"), parent="t8"),
    ]

    places = map_projects(terminals)

    # Alone in its folder: the standalone list; in a project's folder: listed there.
    assert _summary_of(places)["t6"] == ("t1", "standalone", None, None, 0)
    assert _summary_of(places)["t7"] == ("t1", "standalone", "acme-shop", "t2", 0)
    # A one-off that started sessions of its own leads its folder's project.
    assert _summary_of(places)["t8"] == ("t1", "orchestrator", "notes", "t8", 0)
    assert _summary_of(places)["t9"] == ("t8", "stream", "notes", "t8", 1)


def test_a_stream_whose_parent_is_in_another_project_tops_its_own_folder_project() -> None:
    terminals = [
        make_terminal("t7", cwd=_SHOP_PATH),
        make_terminal("t8", cwd=_SHOP_PATH, parent="t7"),
        make_terminal("t48", cwd=_API_FOLDER, parent="t7"),
    ]

    place = map_projects(terminals)["t48"]

    assert (place.parent, place.role, place.depth, place.project_label, place.project_root) == (
        "t7",
        SessionRole.STREAM,
        0,
        "acme-api",
        "t48",
    )


def test_a_standalone_session_in_a_project_folder_is_listed_in_that_project() -> None:
    terminals = [
        make_terminal("t7", cwd=_SHOP_PATH),
        make_terminal("t8", cwd=_SHOP_PATH, parent="t7"),
        make_terminal("t9", cwd=_SHOP_PATH),
        make_terminal("t30", cwd=_API_FOLDER),
        make_terminal("t31", cwd=_API_FOLDER),
    ]

    places = map_projects(terminals)

    assert _summary_of(places)["t9"] == (None, "standalone", "acme-shop", "t7", 0)
    # Only standalone sessions in a folder make no project.
    assert places["t30"].project is None
    assert places["t31"].project is None


def test_a_folder_with_several_orchestrators_is_rooted_at_its_first_top() -> None:
    terminals = [
        make_terminal("t8", cwd=_SHOP_PATH, parent="t7"),
        make_terminal("t7", cwd=_SHOP_PATH),
        make_terminal("t9", cwd=_SHOP_PATH, marked_orchestrator=True),
    ]

    places = map_projects(terminals)

    assert [places[address].role for address in ("t7", "t9")] == [
        SessionRole.ORCHESTRATOR,
        SessionRole.ORCHESTRATOR,
    ]
    assert {place.project_root for place in places.values()} == {"t7"}


@pytest.mark.parametrize(
    "stream, workset_parents, expected_parent",
    [
        (make_terminal("t48", parent="t5"), {"t48": "acme-lead"}, "t7"),
        (make_terminal("t48"), {"t48": "acme-lead"}, "t7"),
        (make_terminal("t48", parent="t5"), {"t48": "nobody"}, None),
        (make_terminal("t48", parent="t5", linked_parent="t9"), {"t48": "acme-lead"}, "t9"),
        (make_terminal("t48", parent="t9"), {"t48": "acme-lead"}, "t9"),
        (make_terminal("t48", name="stream-checkout"), {"t48": "stream-checkout"}, None),
    ],
    ids=[
        "host-parent-gone",
        "no-host-parent",
        "name-matches-nothing",
        "live-link-wins",
        "live-host-parent-wins",
        "own-name",
    ],
)
def test_a_workset_parent_attaches_a_session_only_after_link_and_host_parent(
    stream: Terminal, workset_parents: dict[str, str], expected_parent: str | None
) -> None:
    terminals = [
        make_terminal("t7", name="acme-lead"),
        make_terminal("t9", name="other-lead"),
        stream,
    ]

    place = map_projects(terminals, workset_parents=workset_parents)["t48"]

    assert place.parent == expected_parent
    assert place.role is (SessionRole.STANDALONE if expected_parent is None else SessionRole.STREAM)


def test_a_workset_parent_name_two_live_sessions_share_is_ignored_with_one_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_map_module, "_reported_ambiguous_workset_parents", set())
    handler = RecordingHandler()
    project_map_module.logger.addHandler(handler)
    terminals = [
        make_terminal("t7", name="acme-lead"),
        make_terminal("t8", name="acme-lead"),
        make_terminal("t48", parent="t5"),
    ]
    try:
        for _ in range(2):
            place = map_projects(terminals, workset_parents={"t48": "acme-lead"})["t48"]
            assert (place.parent, place.role) == (None, SessionRole.STANDALONE)
    finally:
        project_map_module.logger.removeHandler(handler)

    assert [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ] == [
        "workset parent ignored terminal=t48 name=acme-lead: several live agent sessions "
        "have it (t7, t8)"
    ]


def test_workset_parents_that_make_a_cycle_are_cut() -> None:
    terminals = [make_terminal("t2", name="alpha"), make_terminal("t3", name="beta")]

    places = map_projects(terminals, workset_parents={"t2": "beta", "t3": "alpha"})

    # The first in the host's order attaches; the second would close the cycle and is skipped.
    assert (places["t2"].parent, places["t3"].parent) == ("t3", None)


def test_a_workset_parent_never_beats_a_host_parent_in_a_cycle() -> None:
    # A's host parent is B; B has no live host parent and its workset names A.
    terminals = [
        make_terminal("t2", name="alpha", parent="t3"),
        make_terminal("t3", name="beta", parent="t9"),
    ]

    places = map_projects(terminals, workset_parents={"t3": "alpha"})

    assert (places["t2"].parent, places["t3"].parent) == ("t3", None)


def test_a_stream_sharing_its_name_with_its_orchestrator_reattaches_without_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_map_module, "_reported_ambiguous_workset_parents", set())
    handler = RecordingHandler()
    project_map_module.logger.addHandler(handler)
    terminals = [
        make_terminal("t9", name="acme-shop"),
        make_terminal("t48", name="acme-shop", parent="t7"),
    ]
    try:
        place = map_projects(terminals, workset_parents={"t48": "acme-shop"})["t48"]
    finally:
        project_map_module.logger.removeHandler(handler)

    assert (place.parent, place.role) == ("t9", SessionRole.STREAM)
    assert [record for record in handler.records if record.levelno == logging.WARNING] == []
