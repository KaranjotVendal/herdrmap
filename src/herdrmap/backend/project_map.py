from __future__ import annotations

from pathlib import PurePosixPath

from herdrmap.core.models import (
    AgentStatus,
    ProjectFolder,
    ProjectPlace,
    SessionRole,
    Terminal,
    TerminalState,
)
from herdrmap.utils.config import AGENT_INTERPRETERS, KNOWN_AGENT_ENTRY_POINTS, KNOWN_AGENT_NAMES
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_OPTION_PREFIX = "-"
# (terminal address, name) pairs whose link by name was already reported as ambiguous.
_reported_ambiguous_names: set[tuple[str, str]] = set()
# (terminal address, name) pairs whose workset parent name was already reported as ambiguous.
_reported_ambiguous_workset_parents: set[tuple[str, str]] = set()
# The roles whose sessions are grouped into folder projects.
_PROJECT_ROLES = frozenset({SessionRole.ORCHESTRATOR, SessionRole.STREAM, SessionRole.STANDALONE})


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


def _workset_named_parent(
    terminal: Terminal, workset_parent: str | None, live_agent_names: dict[str, list[str]]
) -> str | None:
    # The session a workset's "Parent:" line names: the one live agent session other than the
    # terminal itself with that name (a stream may share its name with its orchestrator). None
    # when no other session has it, and when several do (warned once per run for each
    # terminal and name).
    if workset_parent is None:
        return None
    candidates = [
        address
        for address in live_agent_names.get(workset_parent, [])
        if address != terminal.address
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        reported = (terminal.address, workset_parent)
        if reported not in _reported_ambiguous_workset_parents:
            _reported_ambiguous_workset_parents.add(reported)
            logger.warning(
                f"workset parent ignored terminal={terminal.address} name={workset_parent}: "
                f"several live agent sessions have it ({', '.join(candidates)})"
            )
    return None


def effective_parent(terminal: Terminal, live_agents: set[str]) -> str | None:
    # The first live agent session (other than the terminal itself) among a herdrmap link
    # (first by the name it recorded, _named_parent, else by the address it recorded) and the
    # host's own parent. A stale link (gone, finished, not an agent, a name with no single
    # match) falls back to the host's parent. The workset's "Parent:" line comes after both
    # (_live_parents).
    others = live_agents - {terminal.address}
    named = _named_parent(terminal, others)
    if named is not None:
        return named
    linked = terminal.linked_parent
    if linked is not None:
        if linked in others:
            return linked
        logger.debug(
            f"stale link ignored terminal={terminal.address} linked_parent={linked} "
            f"host_parent={terminal.parent}"
        )
    if terminal.parent is not None and terminal.parent in others:
        return terminal.parent
    return None


def _reaches(start: str, target: str, parents: dict[str, str]) -> bool:
    # Whether walking up the parents from `start` meets `target` (or loops without it).
    seen: set[str] = set()
    current: str | None = start
    while current is not None and current not in seen:
        if current == target:
            return True
        seen.add(current)
        current = parents.get(current)
    return False


def _live_parents(terminals: list[Terminal], workset_parents: dict[str, str]) -> dict[str, str]:
    # Each mapped terminal's parent, when it has one: first every link or host parent
    # (effective_parent), then, for a terminal still without one, the session its workset's
    # "Parent:" line names, unless that edge would close a cycle with the edges already
    # resolved (a workset edge never beats a link or host edge). Only live agent sessions are
    # mapped and only they are parents: a parent that is gone (or finished, or not an agent
    # session) counts as no parent.
    mapped = {terminal.address for terminal in terminals if is_live_agent_session(terminal)}
    live_agent_names: dict[str, list[str]] = {}
    for terminal in terminals:
        if terminal.address in mapped and terminal.name is not None:
            live_agent_names.setdefault(terminal.name, []).append(terminal.address)
    live_terminals = [terminal for terminal in terminals if terminal.address in mapped]
    parents: dict[str, str] = {}
    for terminal in live_terminals:
        parent = effective_parent(terminal, mapped)
        if parent is not None:
            parents[terminal.address] = parent
    for terminal in live_terminals:
        if terminal.address in parents:
            continue
        from_workset = _workset_named_parent(
            terminal, workset_parents.get(terminal.address), live_agent_names
        )
        if from_workset is None:
            continue
        if _reaches(from_workset, terminal.address, parents):
            logger.debug(
                f"workset parent ignored terminal={terminal.address} parent={from_workset}: "
                "it would make a cycle"
            )
            continue
        parents[terminal.address] = from_workset
    return parents


def _without_cycles(parents: dict[str, str], host_order: dict[str, int]) -> dict[str, str]:
    # A host should never report a cycle (but a workset Parent line can make one), and a chain
    # is walked to its top, so one would loop forever. Each cycle is cut at the terminal the
    # host lists first, which then has no parent. Own-parent links are already dropped by
    # effective_parent.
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


def _folder_of(terminal: Terminal, folders: dict[str, ProjectFolder]) -> ProjectFolder:
    return folders.get(terminal.address) or ProjectFolder(
        machine=terminal.machine, path=terminal.cwd
    )


def project_label(folder: ProjectFolder) -> str:
    # The folder's name, else (a root folder) its path.
    return folder.path.name or str(folder.path)


def _role(
    terminal: Terminal,
    *,
    parent: str | None,
    children: list[str],
    home_bases: set[str],
) -> SessionRole:
    # A marked orchestrator is a home base when it started another marked orchestrator, else an
    # orchestrator (with a parent, without children, or with children elsewhere too).
    # Unmarked: started by a home base, a one-off that is standalone unless it started
    # sessions of its own (then an orchestrator); with any other parent a stream; an
    # orchestrator with children; else standalone.
    if terminal.marked_orchestrator:
        if terminal.address in home_bases:
            return SessionRole.HOME_BASE
        return SessionRole.ORCHESTRATOR
    if parent is not None and parent not in home_bases:
        return SessionRole.STREAM
    if children:
        return SessionRole.ORCHESTRATOR
    return SessionRole.STANDALONE


def _project_depth(address: str, parents: dict[str, str], members: set[str]) -> int:
    # How many of its ancestors are in its project, following parents while they are.
    depth = 0
    parent = parents.get(address)
    while parent is not None and parent in members:
        depth += 1
        parent = parents.get(parent)
    return depth


def _coordinator(address: str, parents: dict[str, str], roles: dict[str, SessionRole]) -> str:
    # The nearest orchestrator or home base at or above the terminal, else its chain's top.
    current = address
    while True:
        if roles.get(current) in {SessionRole.ORCHESTRATOR, SessionRole.HOME_BASE}:
            return current
        if current not in parents:
            return current
        current = parents[current]


def _project_root(
    members: list[str], parents: dict[str, str], roles: dict[str, SessionRole]
) -> str:
    # Its one orchestrator, else its first top (a member whose parent is not a member), in
    # the host's order (members are in it).
    orchestrators = [address for address in members if roles[address] is SessionRole.ORCHESTRATOR]
    if len(orchestrators) == 1:
        return orchestrators[0]
    member_set = set(members)
    return next(address for address in members if parents.get(address) not in member_set)


def map_projects(
    terminals: list[Terminal],
    folders: dict[str, ProjectFolder] | None = None,
    workset_parents: dict[str, str] | None = None,
) -> dict[str, ProjectPlace]:
    # Every terminal's place, by address. Parents are global (effective_parent, with each
    # session's workset "Parent:" name by address); roles follow _role; a view tab is a view.
    # Projects are folders (`folders` by address, as worked out by the caller; a terminal
    # without one is grouped by its own folder): the orchestrators, streams and standalone
    # sessions sharing a folder are one project when at least one of them is not standalone.
    # A lone standalone session (or several sharing a folder) and a home base are in no
    # project; the tree inside a project uses only parents in that project.
    folders = folders or {}
    host_order = {terminal.address: position for position, terminal in enumerate(terminals)}
    parents = _without_cycles(_live_parents(terminals, workset_parents or {}), host_order)
    children: dict[str, list[str]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    folder_of = {terminal.address: _folder_of(terminal, folders) for terminal in terminals}
    by_address = {terminal.address: terminal for terminal in terminals}
    home_bases = {
        terminal.address
        for terminal in terminals
        if terminal.marked_orchestrator
        and is_live_agent_session(terminal)
        and any(
            by_address[child].marked_orchestrator for child in children.get(terminal.address, [])
        )
    }
    roles: dict[str, SessionRole] = {}
    for terminal in terminals:
        if terminal.view_of is not None:
            roles[terminal.address] = SessionRole.VIEW
        elif not is_live_agent_session(terminal):
            roles[terminal.address] = SessionRole.STANDALONE
        else:
            roles[terminal.address] = _role(
                terminal,
                parent=parents.get(terminal.address),
                children=children.get(terminal.address, []),
                home_bases=home_bases,
            )
    grouped: dict[ProjectFolder, list[str]] = {}
    for terminal in terminals:
        if is_live_agent_session(terminal) and roles[terminal.address] in _PROJECT_ROLES:
            grouped.setdefault(folder_of[terminal.address], []).append(terminal.address)
    project_of: dict[str, tuple[ProjectFolder, str]] = {}
    for folder, members in grouped.items():
        if all(roles[address] is SessionRole.STANDALONE for address in members):
            continue
        root = _project_root(members, parents, roles)
        project_of.update((address, (folder, root)) for address in members)
    members_of = {folder: set(members) for folder, members in grouped.items()}
    places: dict[str, ProjectPlace] = {}
    for terminal in terminals:
        address = terminal.address
        in_project = project_of.get(address)
        folder, root = in_project if in_project is not None else (None, None)
        places[address] = ProjectPlace(
            parent=parents.get(address),
            role=roles[address],
            depth=_project_depth(address, parents, members_of[folder]) if folder is not None else 0,
            coordinator=_coordinator(address, parents, roles),
            project=folder,
            project_label=project_label(folder) if folder is not None else None,
            project_root=root,
        )
    return places
