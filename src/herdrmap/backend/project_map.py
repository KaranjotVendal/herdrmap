from __future__ import annotations

from herdrmap.core.models import AgentStatus, ProjectPlace, SessionRole, Terminal, TerminalState
from herdrmap.utils.config import KNOWN_AGENT_NAMES
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def is_agent_session(agent: str | None, status: AgentStatus) -> bool:
    # A coding agent: it reports a status, or the host names a known agent as its program (one
    # that has not reported yet). Anything else (a shell, a dev server, `tail`) is not a
    # session: it is never a stream and never makes its parent an orchestrator.
    return status is not AgentStatus.NONE or agent in KNOWN_AGENT_NAMES


def is_live_agent_session(terminal: Terminal) -> bool:
    return terminal.state is TerminalState.LIVE and is_agent_session(
        terminal.agent, terminal.status
    )


def effective_parent(terminal: Terminal, live_agents: set[str]) -> str | None:
    # A herdrmap link wins over the host's own parent while the linked orchestrator is a live
    # agent session; a stale link (gone, finished, not an agent) falls back to the host's.
    linked = terminal.linked_parent
    if linked is None:
        return terminal.parent
    if linked in live_agents:
        return linked
    logger.debug(
        f"stale link ignored terminal={terminal.address} linked_parent={linked} "
        f"host_parent={terminal.parent}"
    )
    return terminal.parent


def _live_parents(terminals: list[Terminal]) -> dict[str, str]:
    # Each mapped terminal's parent, when that parent is itself mapped. Only live agent
    # sessions are mapped. A parent that is gone (or finished, or not an agent session) counts
    # as no parent: the stream stands alone as the root of its own project rather than being
    # grouped under a session that no longer coordinates it.
    mapped = {terminal.address for terminal in terminals if is_live_agent_session(terminal)}
    parents: dict[str, str] = {}
    for terminal in terminals:
        if terminal.address not in mapped:
            continue
        parent = effective_parent(terminal, mapped)
        if parent is not None and parent != terminal.address and parent in mapped:
            parents[terminal.address] = parent
    return parents


def _without_cycles(parents: dict[str, str], host_order: dict[str, int]) -> dict[str, str]:
    # A host should never report a cycle, but a chain is walked to its root, so one would loop
    # forever. Each cycle is cut at the terminal the host lists first, which then roots the
    # project. Own-parent links are already dropped by _live_parents.
    acyclic = dict(parents)
    for start in sorted(acyclic, key=host_order.__getitem__):
        path: list[str] = []
        current = start
        while current in acyclic and current not in path:
            path.append(current)
            current = acyclic[current]
        if current in path:
            cut = min(path[path.index(current) :], key=host_order.__getitem__)
            logger.warning(f"project map parent cycle cut at terminal={cut}")
            del acyclic[cut]
    return acyclic


def _root_of(address: str, parents: dict[str, str]) -> str:
    while address in parents:
        address = parents[address]
    return address


def project_label(root: Terminal) -> str:
    # The space the root sits in, else its name, else its folder's name, else (a root folder)
    # its address.
    if root.place is not None and root.place.space:
        return root.place.space
    return root.name or root.cwd.name or root.address


def map_projects(terminals: list[Terminal]) -> dict[str, ProjectPlace]:
    # Every terminal's place, by address. An orchestrator has live children and no live
    # parent; a stream has a live parent (wherever it sits in the host's window: spaces are
    # not reliable, parent links are); everything else, non-agent terminals included, is
    # standalone.
    by_address = {terminal.address: terminal for terminal in terminals}
    host_order = {terminal.address: position for position, terminal in enumerate(terminals)}
    parents = _without_cycles(_live_parents(terminals), host_order)
    has_children = set(parents.values())
    places: dict[str, ProjectPlace] = {}
    for terminal in terminals:
        parent = parents.get(terminal.address)
        if parent is not None:
            role = SessionRole.STREAM
        elif terminal.address in has_children:
            role = SessionRole.ORCHESTRATOR
        else:
            role = SessionRole.STANDALONE
        root = by_address[_root_of(terminal.address, parents)]
        places[terminal.address] = ProjectPlace(
            parent=parent, role=role, project=project_label(root), project_root=root.address
        )
    return places
