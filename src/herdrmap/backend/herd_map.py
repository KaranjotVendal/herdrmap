from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
    ProjectFolder,
    ProjectPlace,
    Session,
    SessionRole,
    ShownProject,
    ShownSession,
    ShowResult,
    Terminal,
    ThreadLink,
    Workset,
)
from herdrmap.core.seams import AttentionSource, BranchReader, Plugin, TerminalHost
from herdrmap.data.git import main_folder
from herdrmap.data.workset import read_workset
from herdrmap.utils.config import (
    GIT_READ_WORKERS,
    SESSIONS_WORKSET_RELATIVE_PATH,
    STREAM_NAME_PREFIX,
    WORKSET_RELATIVE_PATH,
    WORKTREES_FOLDER_SUFFIX,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


@dataclass(frozen=True)
class _FolderFacts:
    # What git says of one local folder: its branch and (when asked) its folder problem.
    branch: str | None
    problem: FolderProblem | None


def _is_read(terminal: Terminal) -> bool:
    # Only the folder of a live local agent session is read; other terminals (shells, dev
    # servers, finished ones, views) and folders on another machine get no git facts.
    return terminal.machine is None and is_live_agent_session(terminal)


def _folders_to_read(terminals: list[Terminal]) -> list[Path]:
    # Each folder to read once, in the order the host first lists it.
    return list(dict.fromkeys(terminal.cwd for terminal in terminals if _is_read(terminal)))


def _read_folder(branch_reader: BranchReader, folder: Path, *, check_folders: bool) -> _FolderFacts:
    # The branch, then (with check_folders) the folder check. A folder with a branch is a work
    # tree, so it is not checked.
    branch = branch_reader.current_branch(folder)
    problem = branch_reader.folder_problem(folder) if check_folders and branch is None else None
    return _FolderFacts(branch=branch, problem=problem)


def _read_folders_and_attention(
    branch_reader: BranchReader,
    folders: list[Path],
    *,
    check_folders: bool,
    attention_source: AttentionSource | None,
    links: list[ThreadLink],
) -> tuple[dict[Path, _FolderFacts], dict[str, Attention]]:
    # Every folder's git facts on up to GIT_READ_WORKERS threads and, at the same time, the one
    # attention read on a thread of its own (its links come from labels and worksets, never
    # from git). Results are collected in the folders' order, so a reader that raises raises
    # here for the first such folder, as it would when read in turn. On that error the map
    # fails at once: reads not yet started are cancelled, and neither the reads already in
    # flight nor the attention read are waited for (they finish on their threads, unused).
    git_readers = ThreadPoolExecutor(max_workers=max(1, min(GIT_READ_WORKERS, len(folders))))
    attention_reader = ThreadPoolExecutor(max_workers=1)
    try:
        attention_future = (
            attention_reader.submit(_read_attention, attention_source, links)
            if attention_source is not None and links
            else None
        )
        folder_futures = {
            folder: git_readers.submit(
                _read_folder, branch_reader, folder, check_folders=check_folders
            )
            for folder in folders
        }
        facts = {folder: future.result() for folder, future in folder_futures.items()}
        attention = attention_future.result() if attention_future is not None else {}
    except BaseException:
        git_readers.shutdown(wait=False, cancel_futures=True)
        attention_reader.shutdown(wait=False, cancel_futures=True)
        raise
    git_readers.shutdown()
    attention_reader.shutdown()
    return facts, attention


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


def _is_one_folder_name(name: str) -> bool:
    # A name that stays one folder down: not empty, no "/", not "." or "..", and no control
    # or other unprintable character (a NUL byte would make the path unusable).
    return (
        bool(name)
        and "/" not in name
        and name not in {".", ".."}
        and all(character.isprintable() for character in name)
    )


class _WorksetReader:
    # Reads for one map build: each folder's main folder (None outside git) and each workset
    # file at most once, however many sessions share them. These are small file reads on the
    # calling thread with no time limit, an accepted risk (as for the docs/streams read
    # before), unlike git commands, which run on the worker pool with a timeout.
    def __init__(self) -> None:
        self._main_folders: dict[Path, Path | None] = {}
        self._worksets: dict[Path, Workset | None] = {}

    def main_folder(self, folder: Path) -> Path | None:
        if folder not in self._main_folders:
            self._main_folders[folder] = main_folder(folder)
        return self._main_folders[folder]

    def workset(self, path: Path) -> Workset | None:
        if path not in self._worksets:
            self._worksets[path] = read_workset(path)
        return self._worksets[path]


def _workset_places(
    terminal: Terminal, root: Terminal | None, role: SessionRole | None, reader: _WorksetReader
) -> list[tuple[Path, Path]]:
    # Each workset file to read, in order, with the folder a thread found there belongs to:
    # a live local agent session's <main folder>/.sessions/<name>/workset.md, then, for a
    # stream, docs/streams/<name without "stream-">/workset.md under its coordinator's folder
    # (ProjectPlace.coordinator) and its own (the same folder for a coordinator). Without a
    # role (before places are known) only the .sessions workset. Folders on another machine are not read, and
    # a name that would read outside its folder is refused.
    if terminal.name is None:
        return []
    places: list[tuple[Path, Path]] = []
    if (
        terminal.machine is None
        and is_live_agent_session(terminal)
        and _is_one_folder_name(terminal.name)
    ):
        sessions_folder = reader.main_folder(terminal.cwd) or terminal.cwd
        relative_path = SESSIONS_WORKSET_RELATIVE_PATH.format(name=terminal.name)
        places.append((sessions_folder / relative_path, sessions_folder))
    stream_folder_name = terminal.name.removeprefix(STREAM_NAME_PREFIX)
    if root is not None and role is SessionRole.STREAM and _is_one_folder_name(stream_folder_name):
        relative_path = WORKSET_RELATIVE_PATH.format(stream=stream_folder_name)
        folders: list[Path] = []
        for candidate in (root, terminal):
            if candidate.machine is None and candidate.cwd not in folders:
                folders.append(candidate.cwd)
        places.extend((folder / relative_path, folder) for folder in folders)
    return places


def _session_workset(
    terminal: Terminal, root: Terminal | None, role: SessionRole | None, reader: _WorksetReader
) -> FoundWorkset | None:
    # The session's goal, Inbox thread and workset parent, each from the first workset (in
    # _workset_places order) that has it, so they may come from different files. A thread's
    # folder is the folder whose workset named it.
    goal: str | None = None
    inbox_thread: str | None = None
    inbox_folder: Path | None = None
    workset_parent: str | None = None
    for path, folder in _workset_places(terminal, root, role, reader):
        workset = reader.workset(path)
        if workset is None:
            continue
        if goal is None:
            goal = workset.goal
        if inbox_thread is None and workset.inbox_thread is not None:
            inbox_thread, inbox_folder = workset.inbox_thread, folder
        if workset_parent is None:
            workset_parent = workset.parent_name
    if goal is None and inbox_thread is None and workset_parent is None:
        return None
    return FoundWorkset(
        goal=goal,
        inbox_thread=inbox_thread,
        inbox_folder=inbox_folder,
        workset_parent=workset_parent,
    )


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


def _worktrees_sibling(folder: Path) -> Path | None:
    # The folder a "<name>-worktrees" folder at or above `folder` keeps worktrees for: its
    # sibling <name> (the nearest such folder wins); None without one.
    for candidate in (folder, *folder.parents):
        name = candidate.name
        if name.endswith(WORKTREES_FOLDER_SUFFIX) and name != WORKTREES_FOLDER_SUFFIX:
            return candidate.with_name(name.removesuffix(WORKTREES_FOLDER_SUFFIX))
    return None


def _project_folder(terminal: Terminal, reader: _WorksetReader) -> ProjectFolder:
    # The folder a session's project is grouped by: on this machine, its repository's main
    # folder (so a worktree counts toward its repository); outside git or on another machine,
    # the sibling of a "-worktrees" folder above it, else its own folder.
    if terminal.machine is None:
        main = reader.main_folder(terminal.cwd)
        if main is not None:
            return ProjectFolder(path=main)
    path = _worktrees_sibling(terminal.cwd) or terminal.cwd
    return ProjectFolder(machine=terminal.machine, path=path)


def thread_link(
    terminal: Terminal, root: Terminal, found: FoundWorkset | None
) -> tuple[str | None, str | None]:
    # The session's Inbox thread and the folder it belongs to: a herdrmap link (label) first,
    # then the workset's "Inbox thread:" line. A linked thread's folder is its coordinator's
    # (root) folder, else the session's own, whichever is on this machine (as the docs/streams
    # worksets are read). A workset thread's folder is the folder whose workset named it: the
    # main folder for a .sessions workset, the root's or own folder for docs/streams. So the
    # same id may report a different folder by source when the session's folder is not its
    # main folder; linked folders are kept as they were.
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
    facts: _FolderFacts | None,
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
        depth=place.depth,
        branch=facts.branch if facts is not None else None,
        goal=found.goal if found is not None else None,
        inbox_thread=thread[0],
        inbox_folder=thread[1],
        workset_parent=found.workset_parent if found is not None else None,
        needs_you=needs_you_reason(terminal.status, None) if is_live_agent else None,
        view_of=terminal.view_of,
        folder_problem=facts.problem if facts is not None else None,
        extras=extras,
    )


def _tree_order(tops: list[str], children: dict[str, list[str]]) -> list[str]:
    # Each top, then each child followed by its own subtree, children in the host's order.
    ordered: list[str] = []
    pending = list(reversed(tops))
    while pending:
        address = pending.pop()
        ordered.append(address)
        pending.extend(reversed(children.get(address, [])))
    return ordered


@dataclass(frozen=True)
class _ArrangedProject:
    label: str
    root: str
    folder: ProjectFolder
    addresses: list[str]


@dataclass(frozen=True)
class _Arrangement:
    # Where each included session goes: the home bases, each project (sessions in tree order)
    # in the host's order of its root, then standalone and other sessions, in the host's order.
    home_bases: list[str]
    projects: list[_ArrangedProject]
    standalone: list[str]
    other: list[str]

    def live_agent_addresses(self) -> list[str]:
        # Home bases, projects and the standalone list hold exactly the live agent sessions.
        return [
            *self.home_bases,
            *(address for project in self.projects for address in project.addresses),
            *self.standalone,
        ]


def _arrange(
    terminals: list[Terminal], places: dict[str, ProjectPlace], *, include_other: bool
) -> _Arrangement:
    members: dict[ProjectFolder, list[str]] = {}
    for terminal in terminals:
        folder = places[terminal.address].project
        if folder is not None:
            members.setdefault(folder, []).append(terminal.address)
    projects: list[_ArrangedProject] = []
    for terminal in terminals:
        place = places[terminal.address]
        if place.project is None or place.project_root != terminal.address:
            continue
        addresses = members[place.project]
        in_project = set(addresses)
        children: dict[str, list[str]] = {}
        tops: list[str] = []
        for address in addresses:
            parent = places[address].parent
            if parent is not None and parent in in_project:
                children.setdefault(parent, []).append(address)
            else:
                tops.append(address)
        projects.append(
            _ArrangedProject(
                label=place.project_label or "",
                root=terminal.address,
                folder=place.project,
                addresses=_tree_order(tops, children),
            )
        )
    return _Arrangement(
        home_bases=[
            terminal.address
            for terminal in terminals
            if places[terminal.address].role is SessionRole.HOME_BASE
        ],
        projects=projects,
        standalone=[
            terminal.address
            for terminal in terminals
            if places[terminal.address].role is SessionRole.STANDALONE
            and places[terminal.address].project is None
            and is_live_agent_session(terminal)
        ],
        other=[
            terminal.address
            for terminal in terminals
            if include_other and not is_live_agent_session(terminal)
        ],
    )


def _is_sessions_workset_read(terminal: Terminal) -> bool:
    # Whose .sessions workset is read: every live agent session on this machine with a name.
    return (
        terminal.machine is None and terminal.name is not None and is_live_agent_session(terminal)
    )


def _build_map(
    terminals: list[Terminal],
    branch_reader: BranchReader,
    *,
    include_other: bool,
    contributions: dict[str, PluginContribution],
    check_folders: bool,
    attention_source: AttentionSource | None,
) -> HerdMap:
    # The .sessions worksets first (their "Parent:" names can set parents) and each live agent
    # session's project folder, then places; then the rest of each session's workset (the
    # docs/streams fallback needs its role and coordinator) and thread link; then every
    # folder's git facts and (given a source) the attention of those links are read at the
    # same time, and each session is built once from them.
    workset_reader = _WorksetReader()
    workset_parents: dict[str, str] = {}
    for terminal in terminals:
        if not _is_sessions_workset_read(terminal):
            continue
        early = _session_workset(terminal, None, None, workset_reader)
        if early is not None and early.workset_parent is not None:
            workset_parents[terminal.address] = early.workset_parent
    folders = {
        terminal.address: _project_folder(terminal, workset_reader)
        for terminal in terminals
        if is_live_agent_session(terminal)
    }
    places = map_projects(terminals, folders, workset_parents)
    by_address = {terminal.address: terminal for terminal in terminals}
    included = [
        terminal for terminal in terminals if include_other or is_live_agent_session(terminal)
    ]
    worksets_by_address: dict[str, FoundWorkset | None] = {}
    thread_links_by_address: dict[str, tuple[str | None, str | None]] = {}
    for terminal in included:
        place = places[terminal.address]
        coordinator = by_address[place.coordinator]
        found = _session_workset(terminal, coordinator, place.role, workset_reader)
        worksets_by_address[terminal.address] = found
        thread_links_by_address[terminal.address] = thread_link(terminal, coordinator, found)
    arrangement = _arrange(terminals, places, include_other=include_other)
    links = [
        ThreadLink(thread_id=thread_id, folder=Path(folder))
        for address in arrangement.live_agent_addresses()
        for thread_id, folder in [thread_links_by_address[address]]
        if thread_id is not None and folder is not None
    ]
    facts, attention = _read_folders_and_attention(
        branch_reader,
        _folders_to_read(terminals),
        check_folders=check_folders,
        attention_source=attention_source,
        links=links,
    )
    sessions = {
        terminal.address: _session(
            terminal,
            places[terminal.address],
            facts=facts[terminal.cwd] if _is_read(terminal) else None,
            found=worksets_by_address[terminal.address],
            thread=thread_links_by_address[terminal.address],
            extras=_extras_of(terminal.address, contributions),
        )
        for terminal in included
    }
    home_bases = [sessions[address] for address in arrangement.home_bases]
    projects = [
        Project(
            label=project.label,
            root=project.root,
            sessions=[sessions[address] for address in project.addresses],
            folder=str(project.folder.path),
            machine=project.folder.machine,
        )
        for project in arrangement.projects
    ]
    standalone = [sessions[address] for address in arrangement.standalone]
    other = [sessions[address] for address in arrangement.other]
    logger.debug(
        f"map built home_bases={len(home_bases)} projects={len(projects)} "
        f"standalone={len(standalone)} other={len(other)} folders_read={len(facts)}"
    )
    herd_map = HerdMap(home_bases=home_bases, projects=projects, standalone=standalone, other=other)
    return _apply_attention(herd_map, attention) if attention else herd_map


def build_map(
    terminals: list[Terminal],
    branch_reader: BranchReader,
    *,
    include_other: bool,
    contributions: dict[str, PluginContribution] | None = None,
    check_folders: bool = False,
) -> HerdMap:
    # Home bases, then projects (the sessions of one folder) in the host's order of their
    # roots, then standalone agent sessions, then (with include_other) every other terminal. With
    # check_folders (map and show, where the result is shown), each session's folder problem.
    # Each distinct local folder of a live agent session is read once, folders concurrently.
    return _build_map(
        terminals,
        branch_reader,
        include_other=include_other,
        contributions=contributions or {},
        check_folders=check_folders,
        attention_source=None,
    )


def _all_sessions(herd_map: HerdMap) -> list[Session]:
    project_sessions = [session for project in herd_map.projects for session in project.sessions]
    return [*herd_map.home_bases, *project_sessions, *herd_map.standalone, *herd_map.other]


def _project_of(herd_map: HerdMap, address: str) -> Project | None:
    return next(
        (
            project
            for project in herd_map.projects
            if any(session.address == address for session in project.sessions)
        ),
        None,
    )


def _folder_selector(project: Project) -> str:
    # How a project is picked by its folder: the path on this machine, "<machine>:<path>" on
    # another.
    return project.folder if project.machine is None else f"{project.machine}:{project.folder}"


def _project_candidate(project: Project) -> str:
    return f"{project.label} (root {project.root}, folder {_folder_selector(project)})"


def _one_project(selector: str, matching: list[Project]) -> Project | None:
    if len(matching) > 1:
        raise AmbiguousSelectorError(
            selector, [_project_candidate(project) for project in matching]
        )
    return matching[0] if matching else None


def select(herd_map: HerdMap, selector: str, *, projects: bool = True) -> Project | Session:
    # A session address first (addresses are unique), then (with `projects`) a project
    # folder ("<path>", or "<machine>:<path>" on another machine; a bare path that two
    # machines share is ambiguous), then a project label, then an exact session name. A label
    # shared by several projects, or a name shared by several sessions, is ambiguous rather
    # than a guess; the candidates name each project's folder, so it can be picked by that.
    sessions = _all_sessions(herd_map)
    by_address = next((session for session in sessions if session.address == selector), None)
    if by_address is not None:
        return by_address
    if projects:
        by_folder = _one_project(
            selector,
            [
                project
                for project in herd_map.projects
                if selector in {_folder_selector(project), project.folder}
            ],
        )
        if by_folder is not None:
            return by_folder
        labelled = _one_project(
            selector, [project for project in herd_map.projects if project.label == selector]
        )
        if labelled is not None:
            return labelled
    named = [session for session in sessions if session.name == selector]
    if len(named) > 1:
        raise AmbiguousSelectorError(
            selector, [f"{session.address} ({session.name})" for session in named]
        )
    if named:
        return named[0]
    raise SelectorNotFoundError(
        f"no project folder or label, session address or session name {selector!r}"
    )


def thread_links(herd_map: HerdMap) -> list[ThreadLink]:
    # Each linked live agent session's thread, with the local folder whose workset named it.
    return [
        ThreadLink(thread_id=session.inbox_thread, folder=Path(session.inbox_folder))
        for session in _live_agent_sessions(herd_map)
        if session.inbox_thread is not None and session.inbox_folder is not None
    ]


def _live_agent_sessions(herd_map: HerdMap) -> list[Session]:
    # Home bases, projects and the standalone list hold exactly the live agent sessions.
    return [
        *herd_map.home_bases,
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


def _apply_attention(herd_map: HerdMap, attention: dict[str, Attention]) -> HerdMap:
    # The map with each linked live agent session's thread attention and needs-you reason.
    return herd_map.model_copy(
        update={
            "home_bases": [_with_attention(session, attention) for session in herd_map.home_bases],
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
    # the host lists. The attention read runs alongside the git reads. Raises HostError when
    # the host cannot be read.
    terminals = host.list_terminals()
    contributions = plugin_contributions(plugins, terminals)
    herd_map = _build_map(
        terminals,
        branch_reader,
        include_other=include_other,
        contributions=contributions,
        check_folders=check_folders,
        attention_source=attention_source,
    )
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
