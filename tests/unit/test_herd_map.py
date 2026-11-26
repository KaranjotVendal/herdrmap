from __future__ import annotations

from pathlib import Path

import pytest
from herdrmap_fakes import FakeBranchReader, make_terminal

from herdrmap.backend.herd_map import build_map
from herdrmap.core.models import AgentStatus, Place, SessionRole, TerminalState


def _write_workset(folder: Path, stream: str, goal: str) -> None:
    workset = folder / "docs" / "streams" / stream / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text(f"# Stream\n\n## Goal\n{goal}\n")


def test_the_branch_is_read_once_per_folder_of_live_local_agent_sessions() -> None:
    shared = Path("/home/dev/acme-shop")
    branch_reader = FakeBranchReader(branches={shared: "main"})
    terminals = [
        make_terminal("t1", cwd=shared),
        make_terminal("t2", cwd=shared, parent="t1"),
        make_terminal("t3", cwd=Path("/home/dev/docs-site")),
        make_terminal("t4", cwd=Path("/home/dev/shell"), agent="zsh", status=AgentStatus.NONE),
        make_terminal("t5", cwd=Path("/home/dev/old"), state=TerminalState.FINISHED),
        make_terminal("build-box/t6", cwd=Path("/home/dev/remote"), machine="build-box"),
    ]

    herd_map = build_map(terminals, branch_reader, include_other=True)

    assert branch_reader.calls == [shared, Path("/home/dev/docs-site")]
    assert [session.branch for session in herd_map.projects[0].sessions] == ["main", "main"]


@pytest.mark.parametrize(
    "workset_under, stream_machine, expected",
    [
        ("root", None, "Ship the checkout flow."),
        ("own", None, "Ship the checkout flow."),
        ("own", "build-box", None),
        (None, None, None),
    ],
    ids=["under-the-orchestrator", "under-its-own-folder", "own-folder-on-another-machine", "none"],
)
def test_a_stream_goal_comes_from_its_workset(
    tmp_path: Path, workset_under: str | None, stream_machine: str | None, expected: str | None
) -> None:
    root_folder = tmp_path / "acme-shop"
    own_folder = tmp_path / "acme-shop-checkout"
    if workset_under is not None:
        folder = root_folder if workset_under == "root" else own_folder
        _write_workset(folder, "checkout", "Ship the checkout flow.")
    stream_address = "t48" if stream_machine is None else f"{stream_machine}/t48"
    terminals = [
        make_terminal("t7", cwd=root_folder),
        make_terminal(
            stream_address,
            name="stream-checkout",
            cwd=own_folder,
            machine=stream_machine,
            parent="t7",
        ),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    assert herd_map.projects[0].sessions[1].goal == expected


def test_only_streams_get_a_workset_goal(tmp_path: Path) -> None:
    folder = tmp_path / "acme-shop"
    for stream in ("acme-lead", "docs-site"):
        _write_workset(folder, stream, "Not a stream's goal.")
    terminals = [
        make_terminal("t7", name="acme-lead", cwd=folder),
        make_terminal("t8", name="helper", cwd=folder, parent="t7"),
        make_terminal("t30", name="docs-site", cwd=folder),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    sessions = [*herd_map.projects[0].sessions, *herd_map.standalone]
    assert [(session.role, session.goal) for session in sessions] == [
        (SessionRole.ORCHESTRATOR, None),
        (SessionRole.STREAM, None),
        (SessionRole.STANDALONE, None),
    ]


def test_a_project_lists_each_stream_right_after_its_parent() -> None:
    terminals = [
        make_terminal("t1", place=Place(space="acme-shop")),
        make_terminal("t2", parent="t1"),
        make_terminal("t3", parent="t1"),
        make_terminal("build-box/t4", machine="build-box", parent="t2"),
    ]

    [project] = build_map(terminals, FakeBranchReader(), include_other=False).projects

    assert [(session.address, session.depth) for session in project.sessions] == [
        ("t1", 0),
        ("t2", 1),
        ("build-box/t4", 2),
        ("t3", 1),
    ]


@pytest.mark.parametrize(
    "include_other, expected_other", [(False, []), (True, ["t2", "t3"])], ids=["default", "all"]
)
def test_terminals_that_are_not_live_agent_sessions_are_listed_only_on_request(
    include_other: bool, expected_other: list[str]
) -> None:
    terminals = [
        make_terminal("t1"),
        make_terminal("t2", agent="zsh", status=AgentStatus.NONE),
        make_terminal("t3", state=TerminalState.FINISHED),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=include_other)

    assert [session.address for session in herd_map.standalone] == ["t1"]
    assert [session.address for session in herd_map.other] == expected_other


@pytest.mark.parametrize(
    "workset_under, stream_machine, expected_folder",
    [
        ("root", None, "acme-shop"),
        ("own", None, "acme-shop-checkout"),
        ("root", "build-box", "acme-shop"),
        ("own", "build-box", None),
    ],
    ids=["root-folder", "own-folder", "remote-stream-local-root", "remote-own-folder-unread"],
)
def test_a_stream_thread_link_records_the_folder_whose_workset_named_it(
    tmp_path: Path, workset_under: str, stream_machine: str | None, expected_folder: str | None
) -> None:
    root_folder = tmp_path / "acme-shop"
    own_folder = tmp_path / "acme-shop-checkout"
    workset = (root_folder if workset_under == "root" else own_folder) / "docs" / "streams"
    (workset / "checkout").mkdir(parents=True)
    (workset / "checkout" / "workset.md").write_text(
        "Inbox thread: msg_01CHECKOUT (thread name x)\n"
    )
    stream_address = "t48" if stream_machine is None else f"{stream_machine}/t48"
    terminals = [
        make_terminal("t7", cwd=root_folder),
        make_terminal(
            stream_address,
            name="stream-checkout",
            cwd=own_folder,
            machine=stream_machine,
            parent="t7",
        ),
    ]

    stream = build_map(terminals, FakeBranchReader(), include_other=False).projects[0].sessions[1]

    expected = None if expected_folder is None else str(tmp_path / expected_folder)
    assert stream.inbox_folder == expected
    assert stream.inbox_thread == (None if expected_folder is None else "msg_01CHECKOUT")


@pytest.mark.parametrize(
    "root_text, own_text, expected_goal, expected_thread, expected_folder",
    [
        (
            "## Goal\nShip the checkout flow.\n",
            "Inbox thread: msg_01CHECKOUT\n",
            "Ship the checkout flow.",
            "msg_01CHECKOUT",
            "acme-shop-checkout",
        ),
        (
            "Inbox thread: msg_01CHECKOUT\n",
            "## Goal\nShip the checkout flow.\n",
            "Ship the checkout flow.",
            "msg_01CHECKOUT",
            "acme-shop",
        ),
        (
            "## Goal\nShip the checkout flow.\nInbox thread: msg_01ROOT\n",
            "## Goal\nSomething else.\nInbox thread: msg_01OWN\n",
            "Ship the checkout flow.",
            "msg_01ROOT",
            "acme-shop",
        ),
    ],
    ids=["goal-at-root-thread-in-own", "thread-at-root-goal-in-own", "root-wins-both"],
)
def test_goal_and_thread_each_come_from_the_first_workset_that_has_them(
    tmp_path: Path,
    root_text: str,
    own_text: str,
    expected_goal: str,
    expected_thread: str,
    expected_folder: str,
) -> None:
    root_folder = tmp_path / "acme-shop"
    own_folder = tmp_path / "acme-shop-checkout"
    for folder, text in ((root_folder, root_text), (own_folder, own_text)):
        workset = folder / "docs" / "streams" / "checkout" / "workset.md"
        workset.parent.mkdir(parents=True)
        workset.write_text(text)
    terminals = [
        make_terminal("t7", cwd=root_folder),
        make_terminal("t48", name="stream-checkout", cwd=own_folder, parent="t7"),
    ]

    stream = build_map(terminals, FakeBranchReader(), include_other=False).projects[0].sessions[1]

    assert (stream.goal, stream.inbox_thread, stream.inbox_folder) == (
        expected_goal,
        expected_thread,
        str(tmp_path / expected_folder),
    )
