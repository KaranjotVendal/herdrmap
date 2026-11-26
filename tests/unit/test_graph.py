from __future__ import annotations

from pathlib import Path

import pytest
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal

from herdrmap.backend.graph import build_graph, card_title, read_graph, thread_links
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    Card,
    CardKind,
    CardStatus,
    CardStatusKind,
    Edge,
    EdgeStyle,
    HerdMap,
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
    )


def _graph_cards(
    *sessions: Session, attention: dict[str, Attention] | None = None
) -> dict[str, Card]:
    project = Project(label="acme-shop", root=sessions[0].address, sessions=list(sessions))
    graph = build_graph(HerdMap(projects=[project]), {}, attention or {})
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
    "status, attention, has_child, expected",
    [
        (AgentStatus.WORKING, _NEEDS_YOU, True, CardStatusKind.NEEDS_YOU),
        (AgentStatus.IDLE, Attention(open_questions=0, actions=2), False, CardStatusKind.NEEDS_YOU),
        (
            AgentStatus.WORKING,
            Attention(open_questions=0, actions=0),
            True,
            CardStatusKind.BUILDING,
        ),
        (AgentStatus.WORKING, None, False, CardStatusKind.BUILDING),
        (AgentStatus.IDLE, None, True, CardStatusKind.WAITING),
        (AgentStatus.DONE, None, True, CardStatusKind.WAITING),
        (AgentStatus.DONE, None, False, CardStatusKind.DONE),
        (AgentStatus.IDLE, None, False, CardStatusKind.IDLE),
        (AgentStatus.BLOCKED, None, False, CardStatusKind.IDLE),
    ],
    ids=[
        "needs-you-beats-building-and-waiting",
        "actions-alone-need-you",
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
) -> None:
    sessions = [_session("t1", status=status, inbox_thread="msg_01HEAD")]
    if has_child:
        sessions.append(_session("t2", parent="t1"))
    thread_attention = {} if attention is None else {"msg_01HEAD": attention}

    cards = _graph_cards(*sessions, attention=thread_attention)

    assert cards["t1"].status.kind is expected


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

    graph = build_graph(HerdMap(projects=[project]), {}, {})

    assert graph.projects[0].edges == [
        Edge(source="t2", target="t1", style=EdgeStyle.DASHED),
        Edge(source="t2", target="t3", style=EdgeStyle.SOLID),
    ]


def test_read_graph_groups_standalone_sessions_apart_and_describes_project_sessions_only(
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
            make_terminal("t30", name="docs-site", cwd=tmp_path / "docs-site"),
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
    assert [(card.address, card.project, card.kind) for card in graph.standalone] == [
        ("t30", None, CardKind.THREAD)
    ]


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
