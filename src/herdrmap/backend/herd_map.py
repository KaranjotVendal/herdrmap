from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue

from herdrmap.backend.project_map import agent_name, is_live_agent_session, map_projects
from herdrmap.core.errors import AmbiguousSelectorError, SelectorNotFoundError
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    FolderProblem,
    FoundWorkset,
    HerdMap,
    NeedsYouReason,
    PluginContribution,
    Project,
    ProjectPlace,
    Session,
    SessionRole,
    ShownProject,
    ShownSession,
    ShowResult,
    Terminal,
    ThreadLink,
)
from herdrmap.core.seams import AttentionSource, BranchReader, Plugin, TerminalHost
from herdrmap.data.workset import read_workset
from herdrmap.utils.config import STREAM_NAME_PREFIX, WORKSET_RELATIVE_PATH
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


class _CachedFolders:
    # One branch read and (with check_folders) at most one folder check per distinct local
    # folder of a live agent session; other terminals (shells, dev servers, finished ones,
    # views) and folders on another machine get neither. A folder with a branch is a work
    # tree, so it is not checked.
    def __init__(self, branch_reader: BranchReader, *, check_folders: bool) -> None:
        self._branch_reader = branch_reader
        self._check_folders = check_folders
        self._branches: dict[Path, str | None] = {}
        self._problems: dict[Path, FolderProblem | None] = {}

    def _is_read(self, terminal: Terminal) -> bool:
        return terminal.machine is None and is_live_agent_session(terminal)

    def branch_of(self, terminal: Terminal) -> str | None:
        if not self._is_read(terminal):
            return None
        if terminal.cwd not in self._branches:
            self._branches[terminal.cwd] = self._branch_reader.current_branch(terminal.cwd)
        return self._branches[terminal.cwd]

    def problem_of(self, terminal: Terminal) -> FolderProblem | None:
        if not self._check_folders or not self._is_read(terminal):
            return None
        if self.branch_of(terminal) is not None:
            return None
        if terminal.cwd not in self._problems:
            self._problems[terminal.cwd] = self._branch_reader.folder_problem(terminal.cwd)
        return self._problems[terminal.cwd]


def needs_you_reason(status: AgentStatus, attention: Attention | None) -> NeedsYouReason | None:
    # Why a live agent session needs the person, the first that applies: its agent's own state
    # (blocked, error), then its Inbox thread (open questions, then open actions).
    if status is AgentStatus.BLOCKED:
        return NeedsYouReason.BLOCKED
    if status is AgentStatus.ERROR:
        return NeedsYouReason.ERROR
    if attention is not None and attention.open_questions > 0:
        return NeedsYouReason.OPEN_QUESTION
    if attention is not None and attention.actions > 0:
        return NeedsYouReason.OPEN_ACTION
    return None


def stream_workset(stream: Terminal, root: Terminal) -> FoundWorkset | None:
    # The stream's goal and Inbox thread, looked for in the workset under its project root's
    # folder and then its own (the same folder for a root). Each comes from the first folder
    # whose workset has it, so the goal and the thread may come from different folders.
    # Folders on another machine are not read.
    if stream.name is None:
        return None
    stream_folder_name = stream.name.removeprefix(STREAM_NAME_PREFIX)
    if not stream_folder_name or "/" in stream_folder_name or stream_folder_name in {".", ".."}:
        # Refuse a name that would read outside docs/streams.
        return None
    relative_path = WORKSET_RELATIVE_PATH.format(stream=stream_folder_name)
    folders: list[Path] = []
    for candidate in (root, stream):
        if candidate.machine is None and candidate.cwd not in folders:
            folders.append(candidate.cwd)
    goal: str | None = None
    inbox_thread: str | None = None
    inbox_folder: Path | None = None
    for folder in folders:
        workset = read_workset(folder / relative_path)
        if workset is None:
            continue
        if goal is None:
            goal = workset.goal
        if inbox_thread is None and workset.inbox_thread is not None:
            inbox_thread, inbox_folder = workset.inbox_thread, folder
    if goal is None and inbox_thread is None:
        return None
    return FoundWorkset(goal=goal, inbox_thread=inbox_thread, inbox_folder=inbox_folder)


def _extras_of(address: str, contributions: dict[str, PluginContribution]) -> dict[str, JsonValue]:
    # The session's extras from each plugin that has some, keyed by plugin name.
    return {
        plugin_name: contribution.extras[address]
        for plugin_name, contribution in contributions.items()
        if address in contribution.extras
    }


def plugin_contributions(
    plugins: list[Plugin], terminals: list[Terminal]
) -> dict[str, PluginContribution]:
    # Each plugin's contribution, by plugin name. A plugin that raises is skipped with a
    # warning: a plugin never breaks map, show or page.
    contributions: dict[str, PluginContribution] = {}
    for plugin in plugins:
        try:
            contribution = plugin.contribute(terminals)
        except Exception as e:  # noqa: BLE001 - a broken plugin must never stop herdrmap
            logger.warning(f"plugin {plugin.name!r} skipped: it failed: {e!r}")
            continue
        if not isinstance(contribution, PluginContribution):
            logger.warning(f"plugin {plugin.name!r} skipped: it returned {type(contribution)}")
            continue
        contributions[plugin.name] = contribution
    return contributions


def _depth_of(address: str, places: dict[str, ProjectPlace]) -> int:
    depth = 0
    parent = places[address].parent
    while parent is not None:
        depth += 1
        parent = places[parent].parent
    return depth


def thread_link(
    terminal: Terminal, root: Terminal, found: FoundWorkset | None
) -> tuple[str | None, str | None]:
    # The session's Inbox thread and the folder it belongs to: a herdrmap link first, then the
    # workset's "Inbox thread:" line. A linked thread's folder follows the workset's order: the
    # orchestrator's (root) folder, else the session's own, whichever is on this machine.
    if terminal.inbox_thread is not None:
        local = next(
            (candidate.cwd for candidate in (root, terminal) if candidate.machine is None), None
        )
        return terminal.inbox_thread, str(local) if local is not None else None
    if found is not None and found.inbox_thread is not None and found.inbox_folder is not None:
        return found.inbox_thread, str(found.inbox_folder)
    return None, None


def _session(
    terminal: Terminal,
    place: ProjectPlace,
    *,
    depth: int,
    folders: _CachedFolders,
    found: FoundWorkset | None,
    thread: tuple[str | None, str | None],
    extras: dict[str, JsonValue],
) -> Session:
    is_live_agent = is_live_agent_session(terminal)
    return Session(
        address=terminal.address,
        name=terminal.name,
        place=terminal.place,
        cwd=str(terminal.cwd),
        machine=terminal.machine,
        agent=agent_name(terminal),
        status=terminal.status,
        state=terminal.state,
        role=place.role,
        parent=place.parent,
        depth=depth,
        branch=folders.branch_of(terminal),
        goal=found.goal if found is not None else None,
        inbox_thread=thread[0],
        inbox_folder=thread[1],
        needs_you=needs_you_reason(terminal.status, None) if is_live_agent else None,
        view_of=terminal.view_of,
        folder_problem=folders.problem_of(terminal),
        extras=extras,
    )


def _tree_order(root: str, children: dict[str, list[str]]) -> list[str]:
    # The root, then each child followed by its own subtree, children in the host's order.
    ordered: list[str] = []
    pending = [root]
    while pending:
        address = pending.pop()
        ordered.append(address)
        pending.extend(reversed(children.get(address, [])))
    return ordered


def build_map(
    terminals: list[Terminal],
    branch_reader: BranchReader,
    *,
    include_other: bool,
    contributions: dict[str, PluginContribution] | None = None,
    check_folders: bool = False,
) -> HerdMap:
    # Projects (an orchestrator and its streams) in the host's order of their orchestrators,
    # then standalone agent sessions, then (with include_other) every other terminal. With
    # check_folders (map and show, where the result is shown), each session's folder problem.
    places = map_projects(terminals)
    by_address = {terminal.address: terminal for terminal in terminals}
    folders = _CachedFolders(branch_reader, check_folders=check_folders)
    sessions: dict[str, Session] = {}
    for terminal in terminals:
        place = places[terminal.address]
        is_live_agent = is_live_agent_session(terminal)
        if not is_live_agent and not include_other:
            continue
        found = None
        if place.role is SessionRole.STREAM:
            found = stream_workset(terminal, by_address[place.project_root])
        sessions[terminal.address] = _session(
            terminal,
            place,
            depth=_depth_of(terminal.address, places),
            folders=folders,
            found=found,
            thread=thread_link(terminal, by_address[place.project_root], found),
            extras=_extras_of(terminal.address, contributions or {}),
        )

    children: dict[str, list[str]] = {}
    for terminal in terminals:
        parent = places[terminal.address].parent
        if parent is not None:
            children.setdefault(parent, []).append(terminal.address)

    projects = [
        Project(
            label=places[terminal.address].project,
            root=terminal.address,
            sessions=[sessions[address] for address in _tree_order(terminal.address, children)],
        )
        for terminal in terminals
        if places[terminal.address].role is SessionRole.ORCHESTRATOR
    ]
    standalone = [
        sessions[terminal.address]
        for terminal in terminals
        if places[terminal.address].role is SessionRole.STANDALONE
        and is_live_agent_session(terminal)
    ]
    other = [
        sessions[terminal.address]
        for terminal in terminals
        if include_other and not is_live_agent_session(terminal)
    ]
    logger.debug(
        f"map built projects={len(projects)} standalone={len(standalone)} other={len(other)}"
    )
    return HerdMap(projects=projects, standalone=standalone, other=other)


def _all_sessions(herd_map: HerdMap) -> list[Session]:
    project_sessions = [session for project in herd_map.projects for session in project.sessions]
    return [*project_sessions, *herd_map.standalone, *herd_map.other]


def _project_of(herd_map: HerdMap, address: str) -> Project | None:
    return next(
        (
            project
            for project in herd_map.projects
            if any(session.address == address for session in project.sessions)
        ),
        None,
    )


def select(herd_map: HerdMap, selector: str, *, projects: bool = True) -> Project | Session:
    # A session address first (addresses are unique), then (with `projects`) a project label,
    # then an exact session name. A label shared by several projects, or a name shared by
    # several sessions, is ambiguous rather than a guess.
    sessions = _all_sessions(herd_map)
    by_address = next((session for session in sessions if session.address == selector), None)
    if by_address is not None:
        return by_address
    labelled = (
        [project for project in herd_map.projects if project.label == selector] if projects else []
    )
    if len(labelled) > 1:
        raise AmbiguousSelectorError(
            selector, [f"{project.label} (root {project.root})" for project in labelled]
        )
    if labelled:
        return labelled[0]
    named = [session for session in sessions if session.name == selector]
    if len(named) > 1:
        raise AmbiguousSelectorError(
            selector, [f"{session.address} ({session.name})" for session in named]
        )
    if named:
        return named[0]
    raise SelectorNotFoundError(f"no project label, session address or session name {selector!r}")


def thread_links(herd_map: HerdMap) -> list[ThreadLink]:
    # Each linked live agent session's thread, with the local folder whose workset named it.
    return [
        ThreadLink(thread_id=session.inbox_thread, folder=Path(session.inbox_folder))
        for session in _live_agent_sessions(herd_map)
        if session.inbox_thread is not None and session.inbox_folder is not None
    ]


def _live_agent_sessions(herd_map: HerdMap) -> list[Session]:
    # Projects and the standalone list hold exactly the live agent sessions.
    return [
        *(session for project in herd_map.projects for session in project.sessions),
        *herd_map.standalone,
    ]


def _read_attention(
    attention_source: AttentionSource, links: list[ThreadLink]
) -> dict[str, Attention]:
    # One read for the whole map. A source should never raise; one that does leaves every
    # thread's attention unknown, with a warning, rather than failing the map.
    if not links:
        return {}
    try:
        return attention_source.thread_attention(links)
    except Exception as e:  # noqa: BLE001 - attention must never break map, show or page
        logger.warning(f"Inbox attention could not be read: {e!r}")
        return {}


def _with_attention(session: Session, attention: dict[str, Attention]) -> Session:
    thread_attention = attention.get(session.inbox_thread) if session.inbox_thread else None
    if thread_attention is None:
        return session
    return session.model_copy(
        update={
            "attention": thread_attention,
            "needs_you": needs_you_reason(session.status, thread_attention),
        }
    )


def with_attention(herd_map: HerdMap, attention_source: AttentionSource) -> HerdMap:
    # The map with each linked live agent session's thread attention and needs-you reason,
    # read once for the whole map.
    attention = _read_attention(attention_source, thread_links(herd_map))
    if not attention:
        return herd_map
    return herd_map.model_copy(
        update={
            "projects": [
                project.model_copy(
                    update={
                        "sessions": [
                            _with_attention(session, attention) for session in project.sessions
                        ]
                    }
                )
                for project in herd_map.projects
            ],
            "standalone": [_with_attention(session, attention) for session in herd_map.standalone],
        }
    )


@dataclass(frozen=True)
class MapReading:
    # One read of the host: the map, what each plugin contributed, and the terminals as the
    # host listed them (with any details it gave), all from the same listing.
    herd_map: HerdMap
    contributions: dict[str, PluginContribution]
    terminals: list[Terminal]


def read_map_with_contributions(
    host: TerminalHost,
    branch_reader: BranchReader,
    *,
    include_other: bool,
    plugins: list[Plugin],
    attention_source: AttentionSource | None = None,
    check_folders: bool = False,
) -> MapReading:
    # The map, with plugin extras on its sessions and (given a source) thread attention, what
    # each plugin contributed, and the terminals it was built from. Plugins see every terminal
    # the host lists. Raises HostError when the host cannot be read.
    terminals = host.list_terminals()
    contributions = plugin_contributions(plugins, terminals)
    herd_map = build_map(
        terminals,
        branch_reader,
        include_other=include_other,
        contributions=contributions,
        check_folders=check_folders,
    )
    if attention_source is not None:
        herd_map = with_attention(herd_map, attention_source)
    return MapReading(herd_map=herd_map, contributions=contributions, terminals=terminals)


def read_map(
    host: TerminalHost,
    branch_reader: BranchReader,
    *,
    include_other: bool,
    plugins: list[Plugin] | None = None,
    attention_source: AttentionSource | None = None,
    check_folders: bool = False,
) -> HerdMap:
    # The map of every terminal the host lists. Raises HostError when the host cannot be read.
    return read_map_with_contributions(
        host,
        branch_reader,
        include_other=include_other,
        plugins=plugins or [],
        attention_source=attention_source,
        check_folders=check_folders,
    ).herd_map


def show(
    host: TerminalHost,
    branch_reader: BranchReader,
    selector: str,
    plugins: list[Plugin] | None = None,
    attention_source: AttentionSource | None = None,
) -> ShowResult:
    # The project or session `selector` names, looked up among every terminal (non-agent and
    # finished ones included). Raises SelectorNotFoundError, AmbiguousSelectorError or HostError.
    herd_map = read_map(
        host,
        branch_reader,
        include_other=True,
        plugins=plugins,
        attention_source=attention_source,
        check_folders=True,
    )
    selected = select(herd_map, selector)
    if isinstance(selected, Project):
        return ShownProject(project=selected)
    project = _project_of(herd_map, selected.address)
    return ShownSession(session=selected, project=project.label if project is not None else None)
