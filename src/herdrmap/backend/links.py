from __future__ import annotations

import re
from pathlib import Path

from herdrmap.backend.herd_map import build_map, select
from herdrmap.core.errors import (
    AmbiguousSelectorError,
    InvalidFolderError,
    LinkRefusedError,
    SelectorNotFoundError,
)
from herdrmap.core.models import (
    HerdMap,
    LinkResult,
    Session,
    StartResult,
    Terminal,
    TerminalState,
)
from herdrmap.core.seams import BranchReader, TerminalHost
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# hc's rule for terminal names, which herdrmap applies to every host.
_TERMINAL_NAME = re.compile(r"[a-z0-9_-]{1,32}")
_THREAD_ID = re.compile(r"msg_[A-Za-z0-9_]+")
_HOME_PREFIX = "~"


def is_valid_name(name: str) -> bool:
    return _TERMINAL_NAME.fullmatch(name) is not None


def is_valid_thread(thread: str) -> bool:
    return _THREAD_ID.fullmatch(thread) is not None


def _live_agents(herd_map: HerdMap) -> list[Session]:
    # Home bases, projects and the standalone list hold exactly the live agent sessions.
    return [
        *herd_map.home_bases,
        *(session for project in herd_map.projects for session in project.sessions),
        *herd_map.standalone,
    ]


def _all_sessions(herd_map: HerdMap) -> list[Session]:
    return [*_live_agents(herd_map), *herd_map.other]


def _session(herd_map: HerdMap, selector: str, *, prefer_live_agents: bool) -> Session:
    # A session by address or exact name (a project label does not name one session). With
    # `prefer_live_agents`, a name shared with finished or non-agent terminals resolves to the
    # one live agent session that has it.
    by_address = next(
        (session for session in _all_sessions(herd_map) if session.address == selector), None
    )
    if by_address is not None:
        return by_address
    if prefer_live_agents:
        named = [session for session in _live_agents(herd_map) if session.name == selector]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise AmbiguousSelectorError(
                selector, [f"{session.address} ({session.name})" for session in named]
            )
    selected = select(herd_map, selector, projects=False)
    if not isinstance(selected, Session):
        raise SelectorNotFoundError(f"no session address or name {selector!r}")
    return selected


def _is_live_agent(herd_map: HerdMap, address: str) -> bool:
    return any(session.address == address for session in _live_agents(herd_map))


def _descendants(herd_map: HerdMap, address: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for session in _all_sessions(herd_map):
        if session.parent is not None:
            children.setdefault(session.parent, []).append(session.address)
    found: set[str] = set()
    pending = [address]
    while pending:
        for child in children.get(pending.pop(), []):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


def _check_link(herd_map: HerdMap, session: Session, target: Session) -> None:
    if target.address == session.address:
        raise LinkRefusedError(f"{session.address} cannot be its own orchestrator")
    if target.address in _descendants(herd_map, session.address):
        raise LinkRefusedError(
            f"{target.address} is under {session.address}; linking them would make a cycle"
        )
    for side, candidate in (("session", session), ("orchestrator", target)):
        if not _is_live_agent(herd_map, candidate.address):
            raise LinkRefusedError(f"the {side} {candidate.address} is not a live agent session")


def _recorded_name(
    herd_map: HerdMap, terminals: dict[str, Terminal], orchestrator: Session
) -> str | None:
    # The name to record a link to `orchestrator` by, so the link follows it when it restarts
    # under a new address with the same name; None (record the address) unless it has a valid
    # name that exactly one live terminal on its machine carries and that, as a selector
    # (`--to`, `--under`), picks out this orchestrator (not another machine's session or a
    # terminal whose address it is).
    name = orchestrator.name
    if name is None or not is_valid_name(name):
        return None
    carriers = [
        terminal
        for terminal in terminals.values()
        if terminal.state is TerminalState.LIVE
        and terminal.machine == orchestrator.machine
        and terminal.name == name
    ]
    if len(carriers) != 1:
        return None
    try:
        selected = _session(herd_map, name, prefer_live_agents=True)
    except SelectorNotFoundError, AmbiguousSelectorError:
        return None
    return name if selected.address == orchestrator.address else None


def _read(host: TerminalHost, branch_reader: BranchReader) -> tuple[HerdMap, dict[str, Terminal]]:
    terminals = host.list_terminals()
    herd_map = build_map(terminals, branch_reader, include_other=True)
    return herd_map, {terminal.address: terminal for terminal in terminals}


def link(
    host: TerminalHost,
    branch_reader: BranchReader,
    *,
    session_selector: str,
    target_selector: str,
    thread: str | None,
) -> LinkResult:
    """Records `target` as the session's orchestrator (by name when the name picks it out
    alone, else by address) and, when given, `thread` as its Inbox thread (replacing the one
    stored; without `thread` the stored one stays). Raises
    SelectorNotFoundError, AmbiguousSelectorError, LinkRefusedError, HostError or
    HostWriteError."""
    herd_map, terminals = _read(host, branch_reader)
    session = _session(herd_map, session_selector, prefer_live_agents=True)
    target = _session(herd_map, target_selector, prefer_live_agents=True)
    _check_link(herd_map, session, target)
    parent_name = _recorded_name(herd_map, terminals, target)
    host.set_links(session.address, target.address, thread, parent_name=parent_name)
    stored_thread = thread if thread is not None else terminals[session.address].inbox_thread
    logger.info(
        f"linked session={session.address} parent={target.address} parent_name={parent_name} "
        f"thread={stored_thread}"
    )
    return LinkResult(address=session.address, parent=target.address, inbox_thread=stored_thread)


def link_thread(
    host: TerminalHost, branch_reader: BranchReader, *, session_selector: str, thread: str
) -> LinkResult:
    """Records `thread` as the session's Inbox thread and nothing else: any orchestrator link
    it has stays as it is, so an orchestrator (which has none) can carry its own thread. The
    result's `parent` is None, since no orchestrator was given. Raises SelectorNotFoundError,
    AmbiguousSelectorError, LinkRefusedError (the session is not a live agent session),
    HostError or HostWriteError."""
    herd_map, _ = _read(host, branch_reader)
    session = _session(herd_map, session_selector, prefer_live_agents=True)
    if not _is_live_agent(herd_map, session.address):
        raise LinkRefusedError(f"the session {session.address} is not a live agent session")
    host.set_links(session.address, None, thread)
    logger.info(f"linked session={session.address} thread={thread} (orchestrator links kept)")
    return LinkResult(address=session.address, parent=None, inbox_thread=thread)


def unlink(host: TerminalHost, branch_reader: BranchReader, *, session_selector: str) -> LinkResult:
    """Removes the session's herdrmap links (orchestrator and Inbox thread); it falls back to
    the host's own parent. Refused when that parent sits under the session through the current
    links, which would make a cycle. Raises SelectorNotFoundError, AmbiguousSelectorError,
    LinkRefusedError, HostError or HostWriteError."""
    herd_map, terminals = _read(host, branch_reader)
    session = _session(herd_map, session_selector, prefer_live_agents=False)
    host_parent = terminals[session.address].parent
    if host_parent is not None and host_parent in _descendants(herd_map, session.address):
        raise LinkRefusedError(
            f"{session.address}'s own parent {host_parent} is under it through herdrmap links; "
            f"unlinking would make a cycle (link {host_parent} elsewhere first)"
        )
    host.clear_links(session.address)
    logger.info(f"unlinked session={session.address}")
    return LinkResult(address=session.address, parent=None, inbox_thread=None)


def _start_folder(orchestrator: Session, cwd: str | None) -> str:
    # The orchestrator's folder by default. A folder given for a local orchestrator is
    # expanded and made absolute here; one for an orchestrator on another machine is passed
    # on unchanged, so it must already be absolute there.
    if cwd is None:
        return orchestrator.cwd
    if orchestrator.machine is None:
        return str(Path(cwd).expanduser().absolute())
    if cwd.startswith(_HOME_PREFIX) or not Path(cwd).is_absolute():
        raise InvalidFolderError(
            f"--cwd {cwd!r}: on {orchestrator.machine} it must be an absolute path"
        )
    return cwd


def start(
    host: TerminalHost,
    branch_reader: BranchReader,
    *,
    name: str,
    orchestrator_selector: str,
    cwd: str | None,
    argv: list[str],
    thread: str | None,
    outlive_orchestrator: bool = True,
) -> StartResult:
    """Starts `argv` as a new terminal under the orchestrator, linked to it (by name as for
    link) and to `thread`, in `cwd` or the orchestrator's folder. It keeps running when the
    orchestrator's program ends unless `outlive_orchestrator` is False. Raises
    SelectorNotFoundError, AmbiguousSelectorError, LinkRefusedError, InvalidFolderError,
    HostError or HostWriteError."""
    herd_map, terminals = _read(host, branch_reader)
    orchestrator = _session(herd_map, orchestrator_selector, prefer_live_agents=True)
    if not _is_live_agent(herd_map, orchestrator.address):
        raise LinkRefusedError(
            f"the orchestrator {orchestrator.address} is not a live agent session"
        )
    folder = _start_folder(orchestrator, cwd)
    # A stream named like its orchestrator would match its own name.
    recorded_name = _recorded_name(herd_map, terminals, orchestrator)
    parent_name = recorded_name if recorded_name != name else None
    address = host.start(
        name,
        orchestrator.address,
        Path(folder),
        argv,
        thread,
        parent_name=parent_name,
        outlive_parent=outlive_orchestrator,
    )
    logger.info(
        f"started address={address} name={name} parent={orchestrator.address} "
        f"parent_name={parent_name} outlives_orchestrator={outlive_orchestrator}"
    )
    return StartResult(
        address=address,
        name=name,
        parent=orchestrator.address,
        cwd=folder,
        outlives_orchestrator=outlive_orchestrator,
    )
