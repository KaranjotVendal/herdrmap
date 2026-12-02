from __future__ import annotations

from collections import Counter
from typing import NamedTuple, assert_never

from herdrmap.core.models import (
    Attention,
    FolderProblem,
    HerdMap,
    NeedsYouReason,
    Place,
    Project,
    Session,
    ShownProject,
    ShownSession,
    ShowResult,
    TerminalState,
)
from herdrmap.utils.config import TEXT_COLUMN_MAX_CELLS
from herdrmap.utils.text import aligned_rows, fit_cells, terminal_safe

_MISSING = "-"
_COLUMN_GAP = "  "
_INDENT = "  "
_NO_SESSIONS = "no agent sessions"
_HOME_BASES_HEADING = "home bases"
_STANDALONE_HEADING = "standalone"
_OTHER_HEADING = "other"
_NEEDS_YOU = "needs you"
_VIEW_OF = "view of"
_UNKNOWN_ATTENTION = "unknown"
# A finished terminal's thread is never read (only live agent sessions are).
_UNCHECKED_ATTENTION = "not checked (finished)"
# Who started a project's top session when that parent sits in another place.
_UNDER = "under"
_FOLDER_PROBLEM_TEXT = {
    FolderProblem.MISSING: "no longer exists",
    FolderProblem.NOT_A_WORK_TREE: "is no longer in a git work tree",
}
_NEEDS_YOU_REASON_TEXT = {
    NeedsYouReason.BLOCKED: "blocked",
    NeedsYouReason.ERROR: "error",
    NeedsYouReason.OPEN_QUESTION: "open question",
    NeedsYouReason.OPEN_ACTION: "open action",
}


def place_text(place: Place | None) -> str | None:
    if place is None:
        return None
    return " / ".join(part for part in (place.space, place.tab) if part) or None


def _label(session: Session) -> str:
    # The session's name, else where it sits in the host's window, else its folder's name.
    folder_name = session.cwd.rstrip("/").rpartition("/")[2]
    return session.name or place_text(session.place) or folder_name or session.address


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _needs_you_marker(session: Session) -> str | None:
    # "needs you" for an agent that is blocked or hit an error (its state already says which),
    # with the count for an Inbox thread's open questions or actions.
    attention = session.attention
    match session.needs_you:
        case None:
            return None
        case NeedsYouReason.OPEN_QUESTION if attention is not None:
            return f"{_NEEDS_YOU} ({_counted(attention.open_questions, 'question')})"
        case NeedsYouReason.OPEN_ACTION if attention is not None:
            return f"{_NEEDS_YOU} ({_counted(attention.actions, 'action')})"
        case _:
            return _NEEDS_YOU


def _state(session: Session) -> str:
    # What the agent is doing; a finished terminal says so, whatever it last reported. A
    # session that needs the person says so after its state.
    if session.state is TerminalState.FINISHED:
        return session.state.value
    marker = _needs_you_marker(session)
    return f"{session.status.value}, {marker}" if marker else session.status.value


def _note(session: Session) -> str:
    # The last column: the session's workset goal, or what a view tab shows.
    if session.view_of is not None:
        return f"{_VIEW_OF} {session.view_of}"
    return session.goal or ""


def _cells(session: Session, depth: int) -> list[str]:
    # Every value is terminal_safe; the name, agent and branch are cut to
    # TEXT_COLUMN_MAX_CELLS. The last column (goal or view) is not padded, so it is kept whole.
    return [
        f"{_INDENT * depth}{terminal_safe(session.address)}",
        fit_cells(_label(session), TEXT_COLUMN_MAX_CELLS),
        fit_cells(session.agent or _MISSING, TEXT_COLUMN_MAX_CELLS),
        _state(session),
        fit_cells(session.branch or _MISSING, TEXT_COLUMN_MAX_CELLS),
        terminal_safe(_note(session)),
    ]


class _Row(NamedTuple):
    # One table row's cells, and the line printed right after it (not part of the table).
    cells: list[str]
    under: str | None = None


class _Section(NamedTuple):
    # One section's heading line (already terminal_safe) and its rows.
    heading: str
    rows: list[_Row]


def _parent_labels(herd_map: HerdMap) -> dict[str, str]:
    # Every session's name (else its address), by address, as a parent note shows it; a name
    # more than one session has is followed by the address.
    sessions = [
        *herd_map.home_bases,
        *(session for project in herd_map.projects for session in project.sessions),
        *herd_map.standalone,
        *herd_map.other,
    ]
    name_counts = Counter(session.name for session in sessions if session.name)
    return {
        session.address: (
            session.address
            if not session.name
            else f"{session.name} ({session.address})"
            if name_counts[session.name] > 1
            else session.name
        )
        for session in sessions
    }


def _under_text(parent: str, parent_labels: dict[str, str]) -> str:
    return f"{_UNDER} {terminal_safe(parent_labels.get(parent, parent))}"


def _plain_section(
    heading: str, sessions: list[Session], *, project_tree: bool = False
) -> _Section:
    # Rows without notes; a project's tree indents each session by its depth.
    return _Section(
        heading,
        [_Row(_cells(session, session.depth + 1 if project_tree else 1)) for session in sessions],
    )


def _project_section(
    project: Project, home_base_addresses: set[str], parent_labels: dict[str, str] | None
) -> _Section:
    # A top session whose parent is outside the project (and not a home base) gets an "under"
    # note: on the heading when every top shares that one parent, else in parentheses on a line
    # after its row (so it never reads as a child row).
    # Without parent_labels there are no notes.
    if parent_labels is None:
        return _plain_section(terminal_safe(project.label), project.sessions, project_tree=True)
    project_addresses = {session.address for session in project.sessions}
    outside_parents = {
        session.address: session.parent
        for session in project.sessions
        if session.depth == 0
        and session.parent is not None
        and session.parent not in project_addresses
        and session.parent not in home_base_addresses
    }
    tops = [session for session in project.sessions if session.depth == 0]
    shared_parents = set(outside_parents.values())
    heading = terminal_safe(project.label)
    if len(outside_parents) == len(tops) and len(shared_parents) == 1:
        heading = f"{heading}{_COLUMN_GAP}{_under_text(shared_parents.pop(), parent_labels)}"
        outside_parents = {}
    rows = []
    for session in project.sessions:
        depth = session.depth + 1
        parent = outside_parents.get(session.address)
        under = (
            f"{_INDENT * (depth + 1)}({_under_text(parent, parent_labels)})"
            if parent is not None
            else None
        )
        rows.append(_Row(_cells(session, depth), under))
    return _Section(heading, rows)


def _sections(herd_map: HerdMap, *, parent_notes: bool) -> list[_Section]:
    # Each section's heading and its rows; every row is indented one level under its heading.
    parent_labels = _parent_labels(herd_map) if parent_notes else None
    home_base_addresses = {session.address for session in herd_map.home_bases}
    sections: list[_Section] = []
    if herd_map.home_bases:
        sections.append(_plain_section(_HOME_BASES_HEADING, herd_map.home_bases))
    sections.extend(
        _project_section(project, home_base_addresses, parent_labels)
        for project in herd_map.projects
    )
    if herd_map.standalone:
        sections.append(_plain_section(_STANDALONE_HEADING, herd_map.standalone))
    if herd_map.other:
        sections.append(_plain_section(_OTHER_HEADING, herd_map.other))
    return sections


def _sections_text(sections: list[_Section]) -> str:
    # Columns line up across the whole output; an "under" line is printed after its row and
    # takes no part in the column widths.
    if not sections:
        return _NO_SESSIONS
    lines = iter(aligned_rows([row.cells for section in sections for row in section.rows]))
    blocks: list[str] = []
    for section in sections:
        block_lines = [section.heading]
        for row, line in zip(section.rows, lines, strict=False):
            block_lines.append(line)
            if row.under is not None:
                block_lines.append(row.under)
        blocks.append("\n".join(block_lines))
    return "\n\n".join(blocks)


def map_text(herd_map: HerdMap) -> str:
    # The home bases, then a tree per project (each top, the sessions under it indented), then
    # standalone sessions, then other terminals. A top session started from another place says
    # who started it.
    return _sections_text(_sections(herd_map, parent_notes=True))


def _project_text(project: Project) -> str:
    return _sections_text(_sections(HerdMap(projects=[project]), parent_notes=False))


def _attention_text(attention: Attention | None, state: TerminalState) -> str:
    if attention is None:
        return _UNCHECKED_ATTENTION if state is TerminalState.FINISHED else _UNKNOWN_ATTENTION
    questions = _counted(attention.open_questions, "open question")
    return f"{questions}, {_counted(attention.actions, 'action')}"


def _session_text(session: Session, project: str | None) -> str:
    # One session's row, uncut (it is not a table), then its details, all terminal_safe.
    row = [
        terminal_safe(session.address),
        terminal_safe(_label(session)),
        terminal_safe(session.agent or _MISSING),
        _state(session),
        terminal_safe(session.branch or _MISSING),
        terminal_safe(_note(session)),
    ]
    folder_text = (
        f"{session.cwd} ({_FOLDER_PROBLEM_TEXT[session.folder_problem]})"
        if session.folder_problem is not None
        else session.cwd
    )
    details = [
        ("role", session.role.value),
        ("project", project),
        ("parent", session.parent),
        ("workset parent", session.workset_parent),
        ("view of", session.view_of),
        ("folder", folder_text),
        ("place", place_text(session.place)),
        ("machine", session.machine),
        ("inbox thread", session.inbox_thread),
        (
            "attention",
            _attention_text(session.attention, session.state) if session.inbox_thread else None,
        ),
        (
            "needs you",
            _NEEDS_YOU_REASON_TEXT[session.needs_you] if session.needs_you is not None else None,
        ),
    ]
    detail_lines = [
        f"{_INDENT}{key}: {terminal_safe(value)}" for key, value in details if value is not None
    ]
    return "\n".join([_COLUMN_GAP.join(row).rstrip(), *detail_lines])


def show_text(result: ShowResult) -> str:
    match result:
        case ShownProject(project=project):
            return _project_text(project)
        case ShownSession(session=session, project=project):
            return _session_text(session, project)
        case _:
            assert_never(result)


def _shown_sessions(shown: HerdMap | ShowResult) -> list[Session]:
    match shown:
        case HerdMap(home_bases=home_bases, projects=projects, standalone=standalone, other=other):
            project_sessions = [session for project in projects for session in project.sessions]
            return [*home_bases, *project_sessions, *standalone, *other]
        case ShownProject(project=project):
            return list(project.sessions)
        case ShownSession(session=session):
            return [session]
        case _:
            assert_never(shown)


def folder_warnings(shown: HerdMap | ShowResult) -> list[str]:
    # One line per shown session whose folder is gone or is no longer a git work tree.
    return [
        terminal_safe(
            f"warning: {session.address} ({_label(session)}): folder {session.cwd} "
            f"{_FOLDER_PROBLEM_TEXT[session.folder_problem]}"
        )
        for session in _shown_sessions(shown)
        if session.folder_problem is not None
    ]
