from __future__ import annotations

from pathlib import PurePosixPath

from herdrmap.core.models import AgentStatus, ProjectPlace, SessionRole, Terminal, TerminalState
from herdrmap.utils.config import AGENT_INTERPRETERS, KNOWN_AGENT_ENTRY_POINTS, KNOWN_AGENT_NAMES
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_OPTION_PREFIX = "-"
# (terminal address, name) pairs whose link by name was already reported as ambiguous.
_reported_ambiguous_names: set[tuple[str, str]] = set()


def _script_argument(arguments: list[str]) -> str | None:
    # An interpreter's script: its first argument that is not an option.
    return next(
        (argument for argument in arguments if not argument.startswith(_OPTION_PREFIX)), None
    )


def agent_program(argv: list[str]) -> str | None:
    # The known agent a command line runs, else None. Its program's basename is a known agent
    # (`claude --resume`, `/usr/local/bin/pi`), or the program is an interpreter (`node`)
    # whose script is one: by its basename (`node /opt/bin/claude`) or by a known entry point
    # (`node .../claude-code/cli.js`). Nothing else on the line is looked at, so a shell or an
    # editor that merely mentions an agent is not one.
    if not argv:
        return None
    program = PurePosixPath(argv[0]).name
    if program in KNOWN_AGENT_NAMES:
        return program
    if program not in AGENT_INTERPRETERS:
        return None
    script = _script_argument(argv[1:])
    if script is None:
        return None
    script_name = PurePosixPath(script).name
    if script_name in KNOWN_AGENT_NAMES:
        return script_name
    return next(
        (
            agent
            for entry_point, agent in KNOWN_AGENT_ENTRY_POINTS.items()
            if script.endswith(entry_point)
        ),
        None,
    )


def is_agent_session(terminal: Terminal) -> bool:
    # A coding agent: it reports a status, the host names a known agent as its program (one
    # that has not reported yet), or its foreground program is a known agent (a shell that
    # resumed one, which the host may still name as the shell). A view tab (view_of) is never
    # one, whatever status it shows. Anything else (a shell, a dev server, `tail`) is not a
    # session: it is never a stream and never makes its parent an orchestrator.
    if terminal.view_of is not None:
        return False
    return (
        terminal.status is not AgentStatus.NONE
        or terminal.agent in KNOWN_AGENT_NAMES
        or agent_program(terminal.foreground_argv) is not None
    )


def is_live_agent_session(terminal: Terminal) -> bool:
    return terminal.state is TerminalState.LIVE and is_agent_session(terminal)


def agent_name(terminal: Terminal) -> str | None:
    # The agent to show for a terminal: the host's name for its program, unless that is not a
    # known agent while a known agent runs in its foreground (a shell that resumed one),
    # whatever status it reports.
    if terminal.agent in KNOWN_AGENT_NAMES:
        return terminal.agent
    return agent_program(terminal.foreground_argv) or terminal.agent


def _named_parent(terminal: Terminal, live_agents: set[str]) -> str | None:
    # The orchestrator a link recorded by name points to now: the one live agent session among
    # the live terminals with that name (a restarted orchestrator; an old terminal left as a
    # shell with the name does not count). None when no candidate is one, and when several are
    # (warned once per run for each terminal and name).
    agents = [address for address in terminal.linked_parent_candidates if address in live_agents]
    if len(agents) == 1:
        return agents[0]
    if len(agents) > 1:
        reported = (terminal.address, terminal.linked_parent_name or "")
        if reported not in _reported_ambiguous_names:
            _reported_ambiguous_names.add(reported)
            logger.warning(
                f"link by name ignored terminal={terminal.address} "
                f"name={terminal.linked_parent_name}: several live agent sessions have it "
                f"({', '.join(agents)})"
            )
    return None


def effective_parent(terminal: Terminal, live_agents: set[str]) -> str | None:
    # A herdrmap link wins over the host's own parent while its orchestrator is a live agent
    # session: first by the name it recorded (_named_parent), else by the address it recorded.
    # A stale link (gone, finished, not an agent, a name with no single match) falls back to
    # the host's.
    named = _named_parent(terminal, live_agents)
    if named is not None:
        return named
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
    # not reliable, parent links are); a view tab is a view; everything else, non-agent
    # terminals included, is standalone.
    by_address = {terminal.address: terminal for terminal in terminals}
    host_order = {terminal.address: position for position, terminal in enumerate(terminals)}
    parents = _without_cycles(_live_parents(terminals), host_order)
    has_children = set(parents.values())
    places: dict[str, ProjectPlace] = {}
    for terminal in terminals:
        parent = parents.get(terminal.address)
        if terminal.view_of is not None:
            role = SessionRole.VIEW
        elif parent is not None:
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
