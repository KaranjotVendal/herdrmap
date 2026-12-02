from __future__ import annotations

from dataclasses import dataclass

from herdrmap.backend.herd_map import read_map_with_contributions
from herdrmap.core.models import (
    AgentStatus,
    Card,
    CardKind,
    CardStatus,
    CardStatusKind,
    Edge,
    EdgeStyle,
    GraphProject,
    HerdMap,
    PluginContribution,
    Project,
    Session,
    SessionGraph,
    TerminalDetails,
)
from herdrmap.core.seams import AttentionSource, BranchReader, Plugin, TerminalHost
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def _status_of(session: Session, children: list[Session]) -> CardStatus:
    # The first that applies: Needs you (with the map's reason: blocked, error, an open
    # question or action), Building, Waiting (a HEAD), then Idle or Done.
    if session.needs_you is not None:
        return CardStatus(kind=CardStatusKind.NEEDS_YOU, reason=session.needs_you)
    if session.status is AgentStatus.WORKING:
        return CardStatus(kind=CardStatusKind.BUILDING)
    done = sum(1 for child in children if child.status is AgentStatus.DONE)
    if done < len(children):
        return CardStatus(
            kind=CardStatusKind.WAITING, done_children=done, live_children=len(children)
        )
    if session.status is AgentStatus.DONE:
        return CardStatus(kind=CardStatusKind.DONE)
    return CardStatus(kind=CardStatusKind.IDLE)


def card_title(session: Session, details: TerminalDetails | None) -> str:
    # The session's workset goal, else the title its program set, else its name, else its
    # address.
    title = details.title if details is not None else None
    return session.goal or title or session.name or session.address


def _card(
    session: Session,
    *,
    project: str | None,
    status: CardStatus,
    is_head: bool,
    unblocks: int,
    details: TerminalDetails | None,
    started_by: str | None = None,
) -> Card:
    return Card(
        address=session.address,
        kind=CardKind.HEAD if is_head else CardKind.THREAD,
        title=card_title(session, details),
        agent=session.agent,
        model=details.model if details is not None else None,
        status=status,
        unblocks=unblocks,
        project=project,
        parent=session.parent,
        depth=session.depth,
        inbox_thread=session.inbox_thread,
        attention=session.attention,
        started_by=started_by,
    )


@dataclass(frozen=True)
class _MapFacts:
    # Across the whole map: each live agent session by address, its live agent children
    # (in any project), its status, and how many WAITING heads are above it.
    sessions: dict[str, Session]
    children: dict[str, list[Session]]
    statuses: dict[str, CardStatus]
    unblocks: dict[str, int]

    def started_by(self, session: Session, group: set[str]) -> str | None:
        # The parent's name (else address) when the parent is not a card of the same group.
        if session.parent is None or session.parent in group:
            return None
        parent = self.sessions.get(session.parent)
        return (parent.name if parent is not None else None) or session.parent


def _map_facts(herd_map: HerdMap) -> _MapFacts:
    # Statuses first (a HEAD's Waiting needs its children, wherever they are), then each
    # session's count of WAITING heads above it.
    sessions = {
        session.address: session
        for session in [
            *herd_map.home_bases,
            *(session for project in herd_map.projects for session in project.sessions),
            *herd_map.standalone,
        ]
    }
    children: dict[str, list[Session]] = {}
    for session in sessions.values():
        if session.parent is not None:
            children.setdefault(session.parent, []).append(session)
    statuses = {
        address: _status_of(session, children.get(address, []))
        for address, session in sessions.items()
    }
    unblocks: dict[str, int] = {}
    for address, session in sessions.items():
        count = 0
        ancestor = session.parent
        while ancestor is not None and ancestor in sessions:
            if statuses[ancestor].kind is CardStatusKind.WAITING:
                count += 1
            ancestor = sessions[ancestor].parent
        unblocks[address] = count
    return _MapFacts(sessions=sessions, children=children, statuses=statuses, unblocks=unblocks)


def _project_graph(
    project: Project, facts: _MapFacts, details: dict[str, TerminalDetails]
) -> GraphProject:
    # One card per session and an edge for each parent link inside the project; a session
    # whose parent is in another project gets no edge, and its card says who started it.
    in_project = {session.address for session in project.sessions}
    cards: list[Card] = []
    edges: list[Edge] = []
    for session in project.sessions:
        is_head = session.address in facts.children
        cards.append(
            _card(
                session,
                project=project.label,
                status=facts.statuses[session.address],
                is_head=is_head,
                unblocks=facts.unblocks[session.address],
                details=details.get(session.address),
                started_by=facts.started_by(session, in_project),
            )
        )
        if session.parent is not None and session.parent in in_project:
            edges.append(
                Edge(source=session.address, target=session.parent, style=EdgeStyle.DASHED)
                if is_head
                else Edge(source=session.parent, target=session.address, style=EdgeStyle.SOLID)
            )
    return GraphProject(label=project.label, root=project.root, cards=cards, edges=edges)


def _loose_card(session: Session, facts: _MapFacts, details: dict[str, TerminalDetails]) -> Card:
    # A card outside any project (a home base, a standalone session): no edges.
    return _card(
        session,
        project=None,
        status=facts.statuses.get(session.address) or _status_of(session, []),
        is_head=session.address in facts.children,
        unblocks=facts.unblocks.get(session.address, 0),
        details=details.get(session.address),
        started_by=facts.started_by(session, set()),
    )


def build_graph(herd_map: HerdMap, details: dict[str, TerminalDetails]) -> SessionGraph:
    # The page's graph: the home bases as cards, one tree of cards per project, then the
    # standalone sessions as plain THREAD cards. `details` (title, model) are by address;
    # attention and needs-you come from the map's sessions.
    facts = _map_facts(herd_map)
    return SessionGraph(
        home_bases=[_loose_card(session, facts, details) for session in herd_map.home_bases],
        projects=[_project_graph(project, facts, details) for project in herd_map.projects],
        standalone=[_loose_card(session, facts, details) for session in herd_map.standalone],
    )


def _with_badges(card: Card, contributions: dict[str, PluginContribution]) -> Card:
    badges = [
        badge
        for contribution in contributions.values()
        for badge in contribution.badges.get(card.address, [])
    ]
    return card.model_copy(update={"badges": badges}) if badges else card


def with_badges(graph: SessionGraph, contributions: dict[str, PluginContribution]) -> SessionGraph:
    # The graph with each card carrying the badges plugins gave its session, in plugin order.
    return graph.model_copy(
        update={
            "home_bases": [_with_badges(card, contributions) for card in graph.home_bases],
            "projects": [
                project.model_copy(
                    update={"cards": [_with_badges(card, contributions) for card in project.cards]}
                )
                for project in graph.projects
            ],
            "standalone": [_with_badges(card, contributions) for card in graph.standalone],
        }
    )


def read_graph(
    host: TerminalHost,
    branch_reader: BranchReader,
    attention_source: AttentionSource,
    plugins: list[Plugin] | None = None,
) -> SessionGraph:
    # The graph of every live agent session the host lists. Titles and models come from the
    # listing when the host gave them, for every card alike; only home-base and project
    # sessions the listing did not describe are asked of the host (standalone cards are hidden
    # by default, and there can be many). Raises HostError when the host cannot list its
    # terminals.
    reading = read_map_with_contributions(
        host,
        branch_reader,
        include_other=False,
        plugins=plugins or [],
        attention_source=attention_source,
    )
    herd_map = reading.herd_map
    card_addresses = {
        *(session.address for session in herd_map.home_bases),
        *(session.address for project in herd_map.projects for session in project.sessions),
        *(session.address for session in herd_map.standalone),
    }
    details = {
        terminal.address: terminal.details
        for terminal in reading.terminals
        if terminal.address in card_addresses and terminal.details is not None
    }
    undescribed = [
        session.address
        for session in [
            *herd_map.home_bases,
            *(session for project in herd_map.projects for session in project.sessions),
        ]
        if session.address not in details
    ]
    if undescribed:
        details.update(host.describe_terminals(undescribed))
    graph = with_badges(build_graph(herd_map, details), reading.contributions)
    logger.debug(
        f"graph built projects={len(graph.projects)} described={len(details)} "
        f"asked_host={len(undescribed)}"
    )
    return graph
