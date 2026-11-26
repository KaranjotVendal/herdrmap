from __future__ import annotations

from pathlib import Path

from herdrmap.backend.herd_map import read_map_with_contributions
from herdrmap.core.models import (
    AgentStatus,
    Attention,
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
    ThreadLink,
)
from herdrmap.core.seams import AttentionSource, BranchReader, Plugin, TerminalHost
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def _status_of(
    session: Session, attention: Attention | None, children: list[Session]
) -> CardStatus:
    # The first that applies: Needs you, Building, Waiting (a HEAD), then Idle or Done.
    if attention is not None and attention.needs_you:
        return CardStatus(kind=CardStatusKind.NEEDS_YOU)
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
    # The stream's workset goal, else the title its program set, else its name, else its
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
    attention: Attention | None,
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
        attention=attention,
    )


def _project_graph(
    project: Project,
    details: dict[str, TerminalDetails],
    attention: dict[str, Attention],
) -> GraphProject:
    # Statuses first (a HEAD's Waiting needs its children), then each card's count of WAITING
    # HEADs above it, then the edges.
    children: dict[str, list[Session]] = {}
    for session in project.sessions:
        if session.parent is not None:
            children.setdefault(session.parent, []).append(session)
    statuses = {
        session.address: _status_of(
            session,
            attention.get(session.inbox_thread) if session.inbox_thread else None,
            children.get(session.address, []),
        )
        for session in project.sessions
    }
    parents = {session.address: session.parent for session in project.sessions}
    cards: list[Card] = []
    edges: list[Edge] = []
    for session in project.sessions:
        unblocks = 0
        ancestor = parents[session.address]
        while ancestor is not None:
            if statuses[ancestor].kind is CardStatusKind.WAITING:
                unblocks += 1
            ancestor = parents.get(ancestor)
        is_head = session.address in children
        cards.append(
            _card(
                session,
                project=project.label,
                status=statuses[session.address],
                is_head=is_head,
                unblocks=unblocks,
                details=details.get(session.address),
                attention=attention.get(session.inbox_thread) if session.inbox_thread else None,
            )
        )
        if session.parent is not None:
            edges.append(
                Edge(source=session.address, target=session.parent, style=EdgeStyle.DASHED)
                if is_head
                else Edge(source=session.parent, target=session.address, style=EdgeStyle.SOLID)
            )
    return GraphProject(label=project.label, root=project.root, cards=cards, edges=edges)


def build_graph(
    herd_map: HerdMap,
    details: dict[str, TerminalDetails],
    attention: dict[str, Attention],
) -> SessionGraph:
    # The page's graph: one tree of cards per project, then the standalone sessions as plain
    # THREAD cards. `details` (title, model) and `attention` are by address and thread id.
    projects = [_project_graph(project, details, attention) for project in herd_map.projects]
    standalone = [
        _card(
            session,
            project=None,
            status=_status_of(session, None, []),
            is_head=False,
            unblocks=0,
            details=details.get(session.address),
            attention=None,
        )
        for session in herd_map.standalone
    ]
    return SessionGraph(projects=projects, standalone=standalone)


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
            "projects": [
                project.model_copy(
                    update={"cards": [_with_badges(card, contributions) for card in project.cards]}
                )
                for project in graph.projects
            ],
            "standalone": [_with_badges(card, contributions) for card in graph.standalone],
        }
    )


def thread_links(herd_map: HerdMap) -> list[ThreadLink]:
    # Each linked project session's thread, with the local folder whose workset named it.
    return [
        ThreadLink(thread_id=session.inbox_thread, folder=Path(session.inbox_folder))
        for project in herd_map.projects
        for session in project.sessions
        if session.inbox_thread is not None and session.inbox_folder is not None
    ]


def read_graph(
    host: TerminalHost,
    branch_reader: BranchReader,
    attention_source: AttentionSource,
    plugins: list[Plugin] | None = None,
) -> SessionGraph:
    # The graph of every live agent session the host lists. Titles and models are asked for
    # project sessions only. Raises HostError when the host cannot list its terminals.
    herd_map, contributions = read_map_with_contributions(
        host, branch_reader, include_other=False, plugins=plugins or []
    )
    project_addresses = [
        session.address for project in herd_map.projects for session in project.sessions
    ]
    details = host.describe_terminals(project_addresses)
    attention = attention_source.thread_attention(thread_links(herd_map))
    graph = with_badges(build_graph(herd_map, details, attention), contributions)
    logger.debug(
        f"graph built projects={len(graph.projects)} described={len(details)} "
        f"threads_read={len(attention)}"
    )
    return graph
