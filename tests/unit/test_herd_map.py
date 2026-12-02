from __future__ import annotations

import logging
import threading
from collections import Counter
from pathlib import Path

import pytest
from herdrmap_fakes import (
    FakeAttentionSource,
    FakeBranchReader,
    FakeTerminalHost,
    RecordingHandler,
    make_terminal,
    map_sessions,
)
from worktree_repos import add_worktree, make_repository

from herdrmap.backend import herd_map as herd_map_module
from herdrmap.backend.graph import build_graph
from herdrmap.backend.herd_map import build_map, read_map, show, thread_links
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    FolderProblem,
    HerdMap,
    NeedsYouReason,
    Place,
    SessionRole,
    ShownSession,
    Terminal,
    TerminalState,
    ThreadLink,
)
from herdrmap.utils.config import GIT_READ_WORKERS


def _write_workset(folder: Path, stream: str, goal: str) -> None:
    workset = folder / "docs" / "streams" / stream / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text(f"# Stream\n\n## Goal\n{goal}\n")


def _write_sessions_workset(folder: Path, name: str, text: str) -> None:
    workset = folder / ".sessions" / name / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text(text)


_SESSIONS_WORKSET = (
    "Session: stream-checkout\n"
    "Parent: acme-shop-orchestrator\n"
    "Goal: Ship the checkout page.\n"
    "Inbox thread: msg_01ABC\n"
)


def test_a_stream_in_a_worktree_reads_its_workset_from_the_main_folder(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    worktree = add_worktree(repository, "acme-shop-checkout", "checkout-flow")
    _write_sessions_workset(repository, "stream-checkout", _SESSIONS_WORKSET)
    terminals = [
        make_terminal("t7", name="acme-shop-orchestrator", cwd=repository),
        make_terminal("t48", name="stream-checkout", cwd=worktree, parent="t7"),
    ]

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))["t48"]

    assert (stream.goal, stream.inbox_thread, stream.inbox_folder, stream.workset_parent) == (
        "Ship the checkout page.",
        "msg_01ABC",
        str(repository),
        "acme-shop-orchestrator",
    )


@pytest.mark.parametrize(
    "name, parent, expected_role",
    [
        ("acme-shop-orchestrator", None, SessionRole.ORCHESTRATOR),
        ("stream-checkout", "t7", SessionRole.STREAM),
        ("docs-helper", None, SessionRole.STANDALONE),
    ],
    ids=["orchestrator", "stream", "standalone"],
)
def test_every_live_local_session_reads_its_sessions_workset_outside_git(
    tmp_path: Path, name: str, parent: str | None, expected_role: SessionRole
) -> None:
    folder = tmp_path / "acme-shop"
    _write_sessions_workset(folder, name, f"Goal: The goal of {name}.\n")
    terminals = [
        make_terminal("t7", name="acme-shop-orchestrator", cwd=folder),
        make_terminal("t48", name="stream-checkout", cwd=folder, parent="t7"),
        make_terminal("t30", name="docs-helper", cwd=folder),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    [session] = [
        session
        for session in [*herd_map.projects[0].sessions, *herd_map.standalone]
        if session.name == name
    ]
    assert (session.role, session.goal) == (expected_role, f"The goal of {name}.")


@pytest.mark.parametrize(
    "sessions_text, expected_goal, expected_thread",
    [
        (None, "From docs streams.", "msg_01DOCS"),
        ("Goal: From sessions.\n", "From sessions.", "msg_01DOCS"),
        (
            "Goal: From sessions.\nInbox thread: msg_01SESSIONS\n",
            "From sessions.",
            "msg_01SESSIONS",
        ),
    ],
    ids=["docs-streams-alone", "sessions-goal-wins", "sessions-thread-wins"],
)
def test_the_sessions_workset_comes_before_docs_streams(
    tmp_path: Path, sessions_text: str | None, expected_goal: str, expected_thread: str
) -> None:
    folder = tmp_path / "acme-shop"
    workset = folder / "docs" / "streams" / "checkout" / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text("## Goal\nFrom docs streams.\nInbox thread: msg_01DOCS\n")
    if sessions_text is not None:
        _write_sessions_workset(folder, "stream-checkout", sessions_text)
    terminals = [
        make_terminal("t7", cwd=folder),
        make_terminal("t48", name="stream-checkout", cwd=folder, parent="t7"),
    ]

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))["t48"]

    assert (stream.goal, stream.inbox_thread, stream.inbox_folder) == (
        expected_goal,
        expected_thread,
        str(folder),
    )


@pytest.mark.parametrize(
    "name, escaped_workset",
    [
        ("helper/../../escape", "escape/workset.md"),
        ("..", "workset.md"),
        (".", ".sessions/workset.md"),
    ],
    ids=["slash", "dot-dot", "dot"],
)
def test_a_name_that_leaves_the_sessions_folder_is_refused(
    tmp_path: Path, name: str, escaped_workset: str
) -> None:
    folder = tmp_path / "acme-shop"
    workset = folder / escaped_workset
    workset.parent.mkdir(parents=True)
    workset.write_text("Goal: Not this session's goal.\n")
    terminals = [make_terminal("t30", name=name, cwd=folder)]

    [session] = build_map(terminals, FakeBranchReader(), include_other=False).standalone

    assert session.goal is None


@pytest.mark.parametrize(
    "name",
    ["acme\x00shop", "stream-acme\x00shop", "acme\nshop", "stream-acme\x1bshop"],
    ids=["nul", "stream-nul", "newline", "stream-escape"],
)
def test_a_name_with_a_control_character_is_not_read(tmp_path: Path, name: str) -> None:
    folder = tmp_path / "acme-shop"
    folder.mkdir()
    terminals = [
        make_terminal("t7", cwd=folder),
        make_terminal("t48", name=name, cwd=folder, parent="t7"),
    ]

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))["t48"]

    assert (stream.goal, stream.inbox_thread, stream.workset_parent) == (None, None, None)


def test_a_session_on_another_machine_reads_no_sessions_workset(tmp_path: Path) -> None:
    folder = tmp_path / "acme-shop"
    _write_sessions_workset(folder, "docs-helper", "Goal: Not read.\nParent: acme-lead\n")
    terminals = [
        make_terminal("build-box/t30", name="docs-helper", cwd=folder, machine="build-box")
    ]

    [session] = build_map(terminals, FakeBranchReader(), include_other=False).standalone

    assert (session.goal, session.workset_parent) == (None, None)


def test_each_folder_main_folder_is_read_once_per_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "acme-shop"
    asked: list[Path] = []

    def counting_main_folder(cwd: Path) -> Path | None:
        asked.append(cwd)
        return None

    monkeypatch.setattr(herd_map_module, "main_folder", counting_main_folder)
    terminals = [
        make_terminal("t7", name="acme-shop-orchestrator", cwd=folder),
        make_terminal("t48", name="stream-checkout", cwd=folder, parent="t7"),
        make_terminal("t49", name="stream-payments", cwd=folder, parent="t7"),
    ]

    build_map(terminals, FakeBranchReader(), include_other=False)

    assert asked == [folder]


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

    assert Counter(branch_reader.calls) == Counter([shared, Path("/home/dev/docs-site")])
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

    assert map_sessions(herd_map)[stream_address].goal == expected


def test_only_streams_read_the_docs_streams_workset(tmp_path: Path) -> None:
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
        make_terminal("t4", parent="t2"),
    ]

    [project] = build_map(terminals, FakeBranchReader(), include_other=False).projects

    assert [(session.address, session.depth) for session in project.sessions] == [
        ("t1", 0),
        ("t2", 1),
        ("t4", 2),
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

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))[
        stream_address
    ]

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

    stream = map_sessions(build_map(terminals, FakeBranchReader(), include_other=False))["t48"]

    assert (stream.goal, stream.inbox_thread, stream.inbox_folder) == (
        expected_goal,
        expected_thread,
        str(tmp_path / expected_folder),
    )


def test_a_view_tab_is_listed_only_under_other_as_a_view_of_its_stream() -> None:
    terminals = [
        make_terminal("t7", place=Place(space="acme-shop")),
        make_terminal("t48", name="stream-checkout", parent="t7"),
        make_terminal("t60", status=AgentStatus.WORKING, view_of="stream-checkout"),
    ]

    default = build_map(terminals, FakeBranchReader(), include_other=False)
    everything = build_map(terminals, FakeBranchReader(), include_other=True)

    assert [session.address for session in default.projects[0].sessions] == ["t7", "t48"]
    assert default.standalone == []
    assert default.other == []
    [view] = everything.other
    assert (view.address, view.role, view.view_of, view.needs_you, view.branch) == (
        "t60",
        SessionRole.VIEW,
        "stream-checkout",
        None,
        None,
    )


@pytest.mark.parametrize(
    "status, expected",
    [
        (AgentStatus.BLOCKED, NeedsYouReason.BLOCKED),
        (AgentStatus.ERROR, NeedsYouReason.ERROR),
        (AgentStatus.WORKING, None),
    ],
    ids=["blocked", "error", "working"],
)
def test_a_live_agent_needs_you_from_its_own_state(
    status: AgentStatus, expected: NeedsYouReason | None
) -> None:
    herd_map = build_map(
        [make_terminal("t30", status=status)], FakeBranchReader(), include_other=False
    )

    assert herd_map.standalone[0].needs_you is expected


def _linked_project(shop: Path) -> list[Terminal]:
    return [
        make_terminal("t7", place=Place(space="acme-shop"), cwd=shop),
        make_terminal("t48", name="stream-checkout", cwd=shop, parent="t7", inbox_thread="msg_01A"),
        make_terminal("t49", name="stream-search", cwd=shop, parent="t7", inbox_thread="msg_01B"),
        make_terminal("t30", cwd=shop, inbox_thread="msg_01C"),
    ]


def test_the_map_reads_attention_once_for_every_linked_session() -> None:
    shop = Path("/home/dev/acme-shop")
    source = FakeAttentionSource(
        attention={
            "msg_01A": Attention(open_questions=2, actions=0),
            "msg_01B": Attention(open_questions=0, actions=0),
            "msg_01C": Attention(open_questions=0, actions=1),
        }
    )

    herd_map = read_map(
        FakeTerminalHost(terminals=_linked_project(shop)),
        FakeBranchReader(),
        include_other=False,
        attention_source=source,
    )

    assert source.calls == [
        [
            ThreadLink(thread_id="msg_01A", folder=shop),
            ThreadLink(thread_id="msg_01B", folder=shop),
            ThreadLink(thread_id="msg_01C", folder=shop),
        ]
    ]
    sessions = {
        session.address: session
        for session in [*herd_map.projects[0].sessions, *herd_map.standalone]
    }
    assert {address: session.needs_you for address, session in sessions.items()} == {
        "t7": None,
        "t48": NeedsYouReason.OPEN_QUESTION,
        "t49": None,
        "t30": NeedsYouReason.OPEN_ACTION,
    }
    assert sessions["t48"].attention == Attention(open_questions=2, actions=0)
    assert sessions["t7"].attention is None


class _BrokenAttentionSource:
    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]:
        raise RuntimeError("inbox down")


def test_an_attention_source_that_raises_leaves_attention_unknown_with_a_warning() -> None:
    handler = RecordingHandler()
    herd_map_logger = logging.getLogger("herdrmap.backend.herd_map")
    herd_map_logger.addHandler(handler)
    try:
        herd_map = read_map(
            FakeTerminalHost(terminals=_linked_project(Path("/home/dev/acme-shop"))),
            FakeBranchReader(),
            include_other=False,
            attention_source=_BrokenAttentionSource(),
        )
    finally:
        herd_map_logger.removeHandler(handler)

    assert all(session.attention is None for session in herd_map.projects[0].sessions)
    assert [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ] == ["Inbox attention could not be read: RuntimeError('inbox down')"]


def test_a_folder_is_checked_once_and_only_when_it_has_no_branch() -> None:
    shop = Path("/home/dev/acme-shop")
    gone = Path("/home/dev/acme-shop-checkout")
    branch_reader = FakeBranchReader(
        branches={shop: "main"}, problems={gone: FolderProblem.MISSING}
    )
    terminals = [
        make_terminal("t7", cwd=shop),
        make_terminal("t48", cwd=gone, parent="t7"),
        make_terminal("t49", cwd=gone, parent="t7"),
        make_terminal("t31", cwd=gone, agent="zsh", status=AgentStatus.NONE),
        make_terminal("build-box/t3", cwd=gone, machine="build-box", parent="t7"),
    ]

    herd_map = build_map(terminals, branch_reader, include_other=True, check_folders=True)

    assert branch_reader.checked == [gone]
    sessions = {
        address: session.folder_problem for address, session in map_sessions(herd_map).items()
    }
    assert sessions == {
        "t7": None,
        "t48": FolderProblem.MISSING,
        "t49": FolderProblem.MISSING,
        "build-box/t3": None,
        "t31": None,
    }


def test_folders_are_not_checked_unless_asked() -> None:
    gone = Path("/home/dev/acme-shop-gone")
    branch_reader = FakeBranchReader(problems={gone: FolderProblem.MISSING})

    herd_map = build_map([make_terminal("t30", cwd=gone)], branch_reader, include_other=False)

    assert branch_reader.checked == []
    assert herd_map.standalone[0].folder_problem is None


# Long enough that a correct run never trips it; a serial read instead waits this long at the
# barrier, which then breaks and fails the test.
_BARRIER_TIMEOUT_SECONDS = 2.0


def _folders(count: int) -> list[Path]:
    return [Path(f"/home/dev/acme-shop-{index}") for index in range(count)]


@pytest.mark.parametrize("reads", ["branch", "check"])
def test_folders_are_read_concurrently(reads: str) -> None:
    # The barrier passes only when GIT_READ_WORKERS reads are in flight at once; read one after
    # another, the first read times out and the map fails. With one worker it would pass
    # vacuously.
    assert GIT_READ_WORKERS > 1
    folders = _folders(GIT_READ_WORKERS)
    barrier = threading.Barrier(GIT_READ_WORKERS, timeout=_BARRIER_TIMEOUT_SECONDS)
    branch_reader = (
        FakeBranchReader(branches=dict.fromkeys(folders, "main"), branch_barrier=barrier)
        if reads == "branch"
        else FakeBranchReader(
            problems=dict.fromkeys(folders, FolderProblem.MISSING),
            check_barrier=barrier,
        )
    )
    terminals = [make_terminal(f"t{index}", cwd=folder) for index, folder in enumerate(folders)]

    herd_map = build_map(terminals, branch_reader, include_other=False, check_folders=True)

    if reads == "branch":
        assert [session.branch for session in herd_map.standalone] == ["main"] * len(folders)
    else:
        assert [session.folder_problem for session in herd_map.standalone] == [
            FolderProblem.MISSING
        ] * len(folders)


def _mixed_terminals() -> list[Terminal]:
    shop, docs, gone, plain = (
        Path("/home/dev/acme-shop"),
        Path("/home/dev/docs-site"),
        Path("/home/dev/acme-shop-checkout"),
        Path("/home/dev/scratch"),
    )
    return [
        make_terminal("t7", name="lead", cwd=shop),
        make_terminal("t30", cwd=plain),
        make_terminal("t48", name="stream-checkout", cwd=gone, parent="t7"),
        make_terminal("t31", cwd=shop, agent="zsh", status=AgentStatus.NONE),
        make_terminal("t49", name="stream-docs", cwd=docs, parent="t7"),
        make_terminal("t50", cwd=shop, parent="t48"),
        make_terminal("build-box/t3", cwd=docs, machine="build-box", parent="t7"),
        make_terminal("t51", cwd=gone),
    ]


def test_the_concurrent_map_matches_a_folder_by_folder_read_in_order() -> None:
    shop, docs, gone = (
        Path("/home/dev/acme-shop"),
        Path("/home/dev/docs-site"),
        Path("/home/dev/acme-shop-checkout"),
    )
    branch_reader = FakeBranchReader(
        branches={shop: "main", docs: "docs-refresh"}, problems={gone: FolderProblem.MISSING}
    )

    herd_map = build_map(_mixed_terminals(), branch_reader, include_other=True, check_folders=True)

    assert _rows(herd_map) == [
        ("t7", "main", None),
        ("t50", "main", None),
        ("t48", None, FolderProblem.MISSING),
        ("t51", None, FolderProblem.MISSING),
        ("t49", "docs-refresh", None),
        ("build-box/t3", None, None),
        ("t30", None, None),
        ("t31", None, None),
    ]
    # Each distinct folder is read once, and only a folder without a branch is checked.
    assert Counter(branch_reader.calls) == Counter([shop, Path("/home/dev/scratch"), gone, docs])
    assert branch_reader.checked.count(gone) == 1
    assert Counter(branch_reader.checked) == Counter([Path("/home/dev/scratch"), gone])


def _rows(herd_map: HerdMap) -> list[tuple[str, str | None, FolderProblem | None]]:
    return [
        (session.address, session.branch, session.folder_problem)
        for session in [
            *(session for project in herd_map.projects for session in project.sessions),
            *herd_map.standalone,
            *herd_map.other,
        ]
    ]


def test_a_folder_read_that_raises_fails_the_map_with_its_error() -> None:
    shop, gone = Path("/home/dev/acme-shop"), Path("/home/dev/acme-shop-checkout")
    failure = RuntimeError("git broke")
    branch_reader = FakeBranchReader(branches={shop: "main"}, failing={gone}, failure=failure)
    terminals = [make_terminal("t7", cwd=shop), make_terminal("t48", cwd=gone, parent="t7")]

    with pytest.raises(RuntimeError) as raised:
        build_map(terminals, branch_reader, include_other=False)

    assert raised.value is failure


def test_attention_is_read_while_the_folders_are_read() -> None:
    # One branch read and the attention read meet at a two-party barrier: it passes only when
    # both are in flight at once.
    shop = Path("/home/dev/acme-shop")
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)
    source = FakeAttentionSource(
        attention={"msg_01A": Attention(open_questions=1, actions=0)}, barrier=barrier
    )
    branch_reader = FakeBranchReader(branches={shop: "main"}, branch_barrier=barrier)

    herd_map = read_map(
        FakeTerminalHost(terminals=[make_terminal("t30", cwd=shop, inbox_thread="msg_01A")]),
        branch_reader,
        include_other=False,
        attention_source=source,
    )

    session = herd_map.standalone[0]
    assert (session.branch, session.attention, session.needs_you) == (
        "main",
        Attention(open_questions=1, actions=0),
        NeedsYouReason.OPEN_QUESTION,
    )


def test_attention_is_asked_for_the_links_of_the_finished_map() -> None:
    shop = Path("/home/dev/acme-shop")
    source = FakeAttentionSource()

    herd_map = read_map(
        FakeTerminalHost(terminals=_linked_project(shop)),
        FakeBranchReader(),
        include_other=True,
        attention_source=source,
    )

    assert source.calls == [thread_links(herd_map)]


def test_a_home_base_with_orchestrators_in_two_folders_makes_two_projects(
    tmp_path: Path,
) -> None:
    lead, shop, api = (tmp_path / name for name in ("lead", "acme-shop", "acme-api"))
    for folder in (lead, shop, api):
        folder.mkdir()
    terminals = [
        make_terminal("t1", name="lead", cwd=lead, marked_orchestrator=True),
        make_terminal("t2", name="shop-lead", cwd=shop, parent="t1", marked_orchestrator=True),
        make_terminal("t3", name="stream-checkout", cwd=shop, parent="t2"),
        make_terminal("t4", name="api-lead", cwd=api, parent="t1", marked_orchestrator=True),
        make_terminal("t5", name="stream-auth", cwd=api, parent="t4"),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    assert [(session.address, session.role) for session in herd_map.home_bases] == [
        ("t1", SessionRole.HOME_BASE)
    ]
    assert [
        (
            project.label,
            project.root,
            project.folder,
            [session.address for session in project.sessions],
        )
        for project in herd_map.projects
    ] == [
        ("acme-shop", "t2", str(shop), ["t2", "t3"]),
        ("acme-api", "t4", str(api), ["t4", "t5"]),
    ]
    assert herd_map.standalone == []


def test_streams_in_a_git_worktree_count_toward_the_main_repository(tmp_path: Path) -> None:
    repository = make_repository(tmp_path)
    worktree = add_worktree(repository, "acme-shop-checkout", "checkout-flow")
    terminals = [
        make_terminal("t7", place=Place(space="elsewhere"), cwd=repository),
        make_terminal("t48", cwd=worktree, parent="t7"),
        make_terminal("t49", cwd=worktree, parent="t48"),
    ]

    [project] = build_map(terminals, FakeBranchReader(), include_other=False).projects

    assert (project.label, project.root, project.folder, project.machine) == (
        "acme-shop",
        "t7",
        str(repository),
        None,
    )
    assert [(session.address, session.depth) for session in project.sessions] == [
        ("t7", 0),
        ("t48", 1),
        ("t49", 2),
    ]


def test_remote_folders_group_by_worktrees_sibling_and_machine() -> None:
    shop = Path("/home/dev/acme-shop")
    terminals = [
        make_terminal("t7", cwd=shop),
        make_terminal("t8", cwd=shop, parent="t7"),
        make_terminal("build-box/t2", cwd=shop, machine="build-box"),
        make_terminal(
            "build-box/t3",
            cwd=Path("/home/dev/acme-shop-worktrees/checkout"),
            machine="build-box",
            parent="build-box/t2",
        ),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    assert [
        (
            project.label,
            project.machine,
            project.folder,
            [session.address for session in project.sessions],
        )
        for project in herd_map.projects
    ] == [
        ("acme-shop", None, str(shop), ["t7", "t8"]),
        ("acme-shop", "build-box", str(shop), ["build-box/t2", "build-box/t3"]),
    ]


def test_a_sessions_workset_parent_reattaches_a_stream_whose_host_parent_is_gone(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "acme-shop"
    _write_sessions_workset(folder, "stream-checkout", _SESSIONS_WORKSET)
    terminals = [
        make_terminal("t9", name="acme-shop-orchestrator", cwd=folder),
        make_terminal("t48", name="stream-checkout", cwd=folder, parent="t7"),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)

    [project] = herd_map.projects
    assert [(session.address, session.role, session.parent) for session in project.sessions] == [
        ("t9", SessionRole.ORCHESTRATOR, None),
        ("t48", SessionRole.STREAM, "t9"),
    ]


def test_a_home_base_one_off_in_a_project_folder_is_a_standalone_card_started_by_it(
    tmp_path: Path,
) -> None:
    lead, shop = tmp_path / "lead", tmp_path / "acme-shop"
    terminals = [
        make_terminal("t1", name="lead", cwd=lead, marked_orchestrator=True),
        make_terminal("t2", name="shop-lead", cwd=shop, parent="t1", marked_orchestrator=True),
        make_terminal("t3", name="quick-fix", cwd=shop, parent="t1"),
        make_terminal("t4", name="lookup", cwd=tmp_path / "scratch", parent="t1"),
    ]

    herd_map = build_map(terminals, FakeBranchReader(), include_other=False)
    graph = build_graph(herd_map, {})

    [project] = graph.projects
    assert [(card.address, card.started_by) for card in project.cards] == [
        ("t2", "lead"),
        ("t3", "lead"),
    ]
    assert project.edges == []
    assert [(session.address, session.role, session.parent) for session in herd_map.standalone] == [
        ("t4", SessionRole.STANDALONE, "t1")
    ]


def test_show_finds_a_home_base_by_name_outside_any_project(tmp_path: Path) -> None:
    terminals = [
        make_terminal("t1", name="lead", cwd=tmp_path / "lead", marked_orchestrator=True),
        make_terminal(
            "t2",
            name="shop-lead",
            cwd=tmp_path / "acme-shop",
            parent="t1",
            marked_orchestrator=True,
        ),
    ]

    shown = show(FakeTerminalHost(terminals=terminals), FakeBranchReader(), "lead")

    assert isinstance(shown, ShownSession)
    assert (shown.session.address, shown.session.role, shown.project) == (
        "t1",
        SessionRole.HOME_BASE,
        None,
    )
