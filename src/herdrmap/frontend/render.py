from __future__ import annotations

from typing import assert_never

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


def _sections(herd_map: HerdMap) -> list[tuple[str, list[list[str]]]]:
    # Each section's heading and its rows; every row is indented one level under its heading.
    sections: list[tuple[str, list[list[str]]]] = []
    if herd_map.home_bases:
        sections.append(
            (_HOME_BASES_HEADING, [_cells(session, 1) for session in herd_map.home_bases])
        )
    sections.extend(
        (
            project.label,
            [_cells(session, session.depth + 1) for session in project.sessions],
        )
        for project in herd_map.projects
    )
    if herd_map.standalone:
        sections.append(
            (_STANDALONE_HEADING, [_cells(session, 1) for session in herd_map.standalone])
        )
    if herd_map.other:
        sections.append((_OTHER_HEADING, [_cells(session, 1) for session in herd_map.other]))
    return sections


def map_text(herd_map: HerdMap) -> str:
    # The home bases, then a tree per project (each top, the sessions under it indented), then
    # standalone sessions, then other terminals; columns line up across the whole output.
    sections = _sections(herd_map)
    if not sections:
        return _NO_SESSIONS
    lines = aligned_rows([row for _heading, rows in sections for row in rows])
    blocks: list[str] = []
    for heading, rows in sections:
        blocks.append("\n".join([terminal_safe(heading), *lines[: len(rows)]]))
        lines = lines[len(rows) :]
    return "\n\n".join(blocks)


def _project_text(project: Project) -> str:
    return map_text(HerdMap(projects=[project]))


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
