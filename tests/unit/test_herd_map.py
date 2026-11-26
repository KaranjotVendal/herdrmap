from __future__ import annotations

from pathlib import Path

import pytest
from herdmap_fakes import FakeBranchReader, make_terminal

from herdmap.backend.herd_map import build_map
from herdmap.core.models import AgentStatus, Place, SessionRole, TerminalState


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
