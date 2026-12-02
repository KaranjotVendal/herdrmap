from __future__ import annotations

from pathlib import Path

import pytest
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal

from herdrmap.backend.graph import build_graph, card_title, read_graph
from herdrmap.backend.herd_map import needs_you_reason, thread_links
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    Card,
    CardKind,
    CardStatus,
    CardStatusKind,
    Edge,
    EdgeStyle,
    FolderProblem,
    HerdMap,
    NeedsYouReason,
    Place,
    Project,
    Session,
    SessionRole,
    TerminalDetails,
    TerminalState,
    ThreadLink,
)

_SHOP = "/home/dev/acme-shop"


def _session(
    address: str,
    *,
    parent: str | None = None,
    status: AgentStatus = AgentStatus.IDLE,
    name: str | None = None,
    goal: str | None = None,
    inbox_thread: str | None = None,
    machine: str | None = None,
    cwd: str = _SHOP,
    attention: Attention | None = None,
) -> Session:
    return Session(
        address=address,
        name=name,
        place=None,
        cwd=cwd,
        machine=machine,
        agent="claude-code",
        status=status,
        state=TerminalState.LIVE,
        role=SessionRole.STREAM if parent else SessionRole.ORCHESTRATOR,
        parent=parent,
        depth=0,
        branch=None,
        goal=goal,
        inbox_thread=inbox_thread,
        attention=attention,
        needs_you=needs_you_reason(status, attention),
    )


def _graph_cards(*sessions: Session) -> dict[str, Card]:
    project = Project(label="acme-shop", root=sessions[0].address, sessions=list(sessions))
    graph = build_graph(HerdMap(projects=[project]), {})
    return {card.address: card for card in graph.projects[0].cards}


_NEEDS_YOU = Attention(open_questions=1, actions=0)


def test_a_card_with_live_agent_children_is_a_head() -> None:
    cards = _graph_cards(_session("t1"), _session("t2", parent="t1"), _session("t3", parent="t2"))

    assert [cards[address].kind for address in ("t1", "t2", "t3")] == [
        CardKind.HEAD,
        CardKind.HEAD,
        CardKind.THREAD,
    ]


@pytest.mark.parametrize(
    "status, attention, has_child, expected, expected_reason",
    [
        (AgentStatus.WORKING, _NEEDS_YOU, True, CardStatusKind.NEEDS_YOU, "open_question"),
        (
            AgentStatus.IDLE,
            Attention(open_questions=0, actions=2),
            False,
            CardStatusKind.NEEDS_YOU,
            "open_action",
        ),
        (AgentStatus.BLOCKED, None, True, CardStatusKind.NEEDS_YOU, "blocked"),
        (AgentStatus.ERROR, None, False, CardStatusKind.NEEDS_YOU, "error"),
        (AgentStatus.BLOCKED, _NEEDS_YOU, False, CardStatusKind.NEEDS_YOU, "blocked"),
        (
            AgentStatus.WORKING,
            Attention(open_questions=0, actions=0),
            True,
            CardStatusKind.BUILDING,
            None,
        ),
        (AgentStatus.WORKING, None, False, CardStatusKind.BUILDING, None),
        (AgentStatus.IDLE, None, True, CardStatusKind.WAITING, None),
        (AgentStatus.DONE, None, True, CardStatusKind.WAITING, None),
        (AgentStatus.DONE, None, False, CardStatusKind.DONE, None),
        (AgentStatus.IDLE, None, False, CardStatusKind.IDLE, None),
        (AgentStatus.UNKNOWN, None, False, CardStatusKind.IDLE, None),
    ],
    ids=[
        "needs-you-beats-building-and-waiting",
        "actions-alone-need-you",
        "blocked-needs-you-and-beats-waiting",
        "error-needs-you",
        "the-agents-own-state-comes-first",
        "building-beats-waiting",
        "building",
        "a-head-waits",
        "a-done-head-still-waits",
        "done",
        "idle",
        "other-statuses-are-idle",
    ],
)
def test_the_first_matching_status_wins(
    status: AgentStatus,
    attention: Attention | None,
    has_child: bool,
    expected: CardStatusKind,
    expected_reason: str | None,
) -> None:
    sessions = [_session("t1", status=status, inbox_thread="msg_01HEAD", attention=attention)]
    if has_child:
        sessions.append(_session("t2", parent="t1"))

    cards = _graph_cards(*sessions)

    assert cards["t1"].status.kind is expected
    assert cards["t1"].status.reason == (
        NeedsYouReason(expected_reason) if expected_reason is not None else None
    )
    assert cards["t1"].attention == attention


@pytest.mark.parametrize(
    "head_status, expected",
    [(AgentStatus.IDLE, CardStatusKind.IDLE), (AgentStatus.DONE, CardStatusKind.DONE)],
    ids=["idle-head", "done-head"],
)
def test_a_head_whose_children_are_all_done_shows_its_own_status(
    head_status: AgentStatus, expected: CardStatusKind
) -> None:
    cards = _graph_cards(
        _session("t1", status=head_status),
        _session("t2", parent="t1", status=AgentStatus.DONE),
        _session("t3", parent="t1", status=AgentStatus.DONE),
    )

    assert cards["t1"].status == CardStatus(kind=expected)
    assert cards["t2"].unblocks == 0


def test_waiting_counts_done_children_of_all_live_children() -> None:
    cards = _graph_cards(
        _session("t1"),
        _session("t2", parent="t1", status=AgentStatus.DONE),
        _session("t3", parent="t1", status=AgentStatus.WORKING),
        _session("t4", parent="t1", status=AgentStatus.DONE),
    )

    assert cards["t1"].status == CardStatus(
        kind=CardStatusKind.WAITING, done_children=2, live_children=3
    )


def test_unblocks_counts_the_waiting_heads_above_a_card() -> None:
    cards = _graph_cards(
        _session("t1"),
        _session("t2", parent="t1"),
        _session("t3", parent="t2", status=AgentStatus.WORKING),
        _session("t4", parent="t3"),
    )

    # t1 and t2 are waiting heads; t3 is a head but building, so it unblocks nothing above.
    assert {address: card.unblocks for address, card in cards.items()} == {
        "t1": 0,
        "t2": 1,
        "t3": 2,
        "t4": 2,
    }


@pytest.mark.parametrize(
    "goal, title, name, expected",
    [
        ("Ship the checkout flow.", "Checkout work", "stream-checkout", "Ship the checkout flow."),
        (None, "Checkout work", "stream-checkout", "Checkout work"),
        (None, None, "stream-checkout", "stream-checkout"),
        (None, None, None, "t48"),
    ],
    ids=["workset-goal", "session-title", "name", "address"],
)
def test_the_title_falls_back_from_goal_to_title_to_name_to_address(
    goal: str | None, title: str | None, name: str | None, expected: str
) -> None:
    session = _session("t48", name=name, goal=goal)

    assert card_title(session, TerminalDetails(title=title)) == expected


def test_a_thread_child_hangs_from_a_solid_edge_and_a_head_child_points_up_dashed() -> None:
    project = Project(
        label="acme-shop",
        root="t1",
        sessions=[_session("t1"), _session("t2", parent="t1"), _session("t3", parent="t2")],
    )

    graph = build_graph(HerdMap(projects=[project]), {})

    assert graph.projects[0].edges == [
        Edge(source="t2", target="t1", style=EdgeStyle.DASHED),
        Edge(source="t2", target="t3", style=EdgeStyle.SOLID),
    ]


def test_read_graph_groups_standalone_sessions_apart_and_asks_about_project_sessions_only(
    tmp_path: Path,
) -> None:
    shop = tmp_path / "acme-shop"
    workset = shop / "docs" / "streams" / "checkout" / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text("## Goal\nShip the checkout flow.\n\nInbox thread: msg_01CHECKOUT\n")
    host = FakeTerminalHost(
        terminals=[
            make_terminal("t7", name="acme-lead", place=Place(space="acme-shop"), cwd=shop),
            make_terminal("t48", name="stream-checkout", cwd=shop, parent="t7"),
            make_terminal(
                "t30",
                name="docs-site",
                cwd=tmp_path / "docs-site",
                details=TerminalDetails(title="Docs", model="sonnet"),
            ),
            make_terminal("t31", agent="zsh", status=AgentStatus.NONE, cwd=shop),
        ],
        details={"t7": TerminalDetails(title="Lead the shop", model="opus")},
    )
    attention_source = FakeAttentionSource(attention={"msg_01CHECKOUT": _NEEDS_YOU})

    graph = read_graph(host, FakeBranchReader(), attention_source)

    assert host.described == [["t7", "t48"]]
    assert attention_source.calls == [[ThreadLink(thread_id="msg_01CHECKOUT", folder=shop)]]
    [project] = graph.projects
    assert [(card.address, card.title, card.model, card.status.kind) for card in project.cards] == [
        ("t7", "Lead the shop", "opus", CardStatusKind.WAITING),
        ("t48", "Ship the checkout flow.", None, CardStatusKind.NEEDS_YOU),
    ]
    # A standalone card takes its title and model from the listing, like a project card.
    assert [
        (card.address, card.project, card.kind, card.title, card.model) for card in graph.standalone
    ] == [("t30", None, CardKind.THREAD, "Docs", "sonnet")]


@pytest.mark.parametrize(
    "with_stream", [True, False], ids=["orchestrator-with-a-stream", "orchestrator-alone"]
)
def test_an_orchestrator_linked_to_its_own_thread_needs_you(*, with_stream: bool) -> None:
    shop = Path("/home/dev/acme-shop")
    terminals = [
        make_terminal(
            "t7",
            name="acme-lead",
            place=Place(space="acme-shop"),
            cwd=shop,
            inbox_thread="msg_01LEAD",
        )
    ]
    if with_stream:
        terminals.append(make_terminal("t48", name="stream-checkout", cwd=shop, parent="t7"))
    attention_source = FakeAttentionSource(attention={"msg_01LEAD": _NEEDS_YOU})

    graph = read_graph(FakeTerminalHost(terminals=terminals), FakeBranchReader(), attention_source)

    assert attention_source.calls == [[ThreadLink(thread_id="msg_01LEAD", folder=shop)]]
    cards = [*(card for project in graph.projects for card in project.cards), *graph.standalone]
    lead = next(card for card in cards if card.address == "t7")
    assert (lead.inbox_thread, lead.attention, lead.status) == (
        "msg_01LEAD",
        _NEEDS_YOU,
        CardStatus(kind=CardStatusKind.NEEDS_YOU, reason=NeedsYouReason.OPEN_QUESTION),
    )


def test_a_blocked_standalone_session_needs_you() -> None:
    host = FakeTerminalHost(terminals=[make_terminal("t30", status=AgentStatus.BLOCKED)])

    graph = read_graph(host, FakeBranchReader(), FakeAttentionSource())

    [card] = graph.standalone
    assert card.status == CardStatus(kind=CardStatusKind.NEEDS_YOU, reason=NeedsYouReason.BLOCKED)


def test_threads_are_read_from_the_folder_whose_workset_linked_them() -> None:
    linked = _session("t2", parent="t1", inbox_thread="msg_01CHECKOUT")
    linked = linked.model_copy(update={"inbox_folder": "/home/dev/acme-shop-checkout"})
    unlinked = _session("t3", parent="t1")
    herd_map = HerdMap(
        projects=[
            Project(label="acme-shop", root="t1", sessions=[_session("t1"), linked, unlinked])
        ]
    )

    assert thread_links(herd_map) == [
        ThreadLink(thread_id="msg_01CHECKOUT", folder=Path("/home/dev/acme-shop-checkout"))
    ]


def test_the_page_asks_the_host_only_for_sessions_listed_without_details() -> None:
    gone = Path("/home/dev/acme-shop-gone")
    host = FakeTerminalHost(
        terminals=[
            make_terminal(
                "t7",
                place=Place(space="acme-shop"),
                cwd=gone,
                details=TerminalDetails(title="Lead the shop", model="opus"),
            ),
            make_terminal("t48", name="stream-checkout", cwd=gone, parent="t7"),
        ],
        details={"t48": TerminalDetails(title="Checkout work")},
    )
    branch_reader = FakeBranchReader(problems={gone: FolderProblem.MISSING})

    graph = read_graph(host, branch_reader, FakeAttentionSource())

    assert host.described == [["t48"]]
    assert [card.title for card in graph.projects[0].cards] == ["Lead the shop", "Checkout work"]
    assert branch_reader.checked == []


def test_home_bases_and_cross_project_parents_get_cards_without_cross_project_edges() -> None:
    lead = _session("t1", name="lead")
    shop_lead = _session("t2", name="shop-lead", parent="t1")
    checkout = _session("t3", parent="t2")
    api_stream = _session("t4", parent="t2", cwd="/home/dev/acme-api")
    herd_map = HerdMap(
        home_bases=[lead],
        projects=[
            Project(label="acme-shop", root="t2", sessions=[shop_lead, checkout]),
            Project(label="acme-api", root="t4", sessions=[api_stream]),
        ],
    )

    graph = build_graph(herd_map, {})

    [home_base] = graph.home_bases
    assert (home_base.kind, home_base.project, home_base.status.live_children) == (
        CardKind.HEAD,
        None,
        1,
    )
    shop, api = graph.projects
    assert [(card.address, card.started_by) for card in shop.cards] == [
        ("t2", "lead"),
        ("t3", None),
    ]
    assert shop.edges == [Edge(source="t2", target="t3", style=EdgeStyle.SOLID)]
    assert [(card.address, card.started_by) for card in api.cards] == [("t4", "shop-lead")]
    assert api.edges == []
    # t2 waits on both its children, the one in another project too.
    assert shop.cards[0].status.live_children == 2
