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

_MISSING = "-"
_COLUMN_GAP = "  "
_INDENT = "  "
_NO_SESSIONS = "no agent sessions"
_STANDALONE_HEADING = "standalone"
_OTHER_HEADING = "other"
_NEEDS_YOU = "needs you"
_VIEW_OF = "view of"
_UNKNOWN_ATTENTION = "unknown"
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
    # The last column: a stream's goal, or what a view tab shows.
    if session.view_of is not None:
        return f"{_VIEW_OF} {session.view_of}"
    return session.goal or ""


def _cells(session: Session, depth: int) -> list[str]:
    return [
        f"{_INDENT * depth}{session.address}",
        _label(session),
        session.agent or _MISSING,
        _state(session),
        session.branch or _MISSING,
        _note(session),
    ]


def _aligned(rows: list[list[str]], widths: list[int]) -> list[str]:
    return [
        _COLUMN_GAP.join(
            cell.ljust(width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    ]


def _widths(rows: list[list[str]]) -> list[int]:
    return [max(len(cell) for cell in column) for column in zip(*rows, strict=True)]


def _sections(herd_map: HerdMap) -> list[tuple[str, list[list[str]]]]:
    # Each section's heading and its rows; every row is indented one level under its heading.
    sections = [
        (
            project.label,
            [_cells(session, session.depth + 1) for session in project.sessions],
        )
        for project in herd_map.projects
    ]
    if herd_map.standalone:
        sections.append(
            (_STANDALONE_HEADING, [_cells(session, 1) for session in herd_map.standalone])
        )
    if herd_map.other:
        sections.append((_OTHER_HEADING, [_cells(session, 1) for session in herd_map.other]))
    return sections


def map_text(herd_map: HerdMap) -> str:
    # A tree per project (orchestrator, streams indented under it), then standalone sessions,
    # then other terminals; columns line up across the whole output.
    sections = _sections(herd_map)
    if not sections:
        return _NO_SESSIONS
    widths = _widths([row for _heading, rows in sections for row in rows])
    blocks = ["\n".join([heading, *_aligned(rows, widths)]) for heading, rows in sections]
    return "\n\n".join(blocks)


def _project_text(project: Project) -> str:
    return map_text(HerdMap(projects=[project]))


def _attention_text(attention: Attention | None) -> str:
    if attention is None:
        return _UNKNOWN_ATTENTION
    questions = _counted(attention.open_questions, "open question")
    return f"{questions}, {_counted(attention.actions, 'action')}"


def _session_text(session: Session, project: str | None) -> str:
    row = _cells(session, 0)
    folder_text = (
        f"{session.cwd} ({_FOLDER_PROBLEM_TEXT[session.folder_problem]})"
        if session.folder_problem is not None
        else session.cwd
    )
    details = [
        ("role", session.role.value),
        ("project", project),
        ("parent", session.parent),
        ("view of", session.view_of),
        ("folder", folder_text),
        ("place", place_text(session.place)),
        ("machine", session.machine),
        ("inbox thread", session.inbox_thread),
        ("attention", _attention_text(session.attention) if session.inbox_thread else None),
        (
            "needs you",
            _NEEDS_YOU_REASON_TEXT[session.needs_you] if session.needs_you is not None else None,
        ),
    ]
    detail_lines = [f"{_INDENT}{key}: {value}" for key, value in details if value is not None]
    return "\n".join([*_aligned([row], [len(cell) for cell in row]), *detail_lines])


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
        case HerdMap(projects=projects, standalone=standalone, other=other):
            project_sessions = [session for project in projects for session in project.sessions]
            return [*project_sessions, *standalone, *other]
        case ShownProject(project=project):
            return list(project.sessions)
        case ShownSession(session=session):
            return [session]
        case _:
            assert_never(shown)


def folder_warnings(shown: HerdMap | ShowResult) -> list[str]:
    # One line per shown session whose folder is gone or is no longer a git work tree.
    return [
        f"warning: {session.address} ({_label(session)}): folder {session.cwd} "
        f"{_FOLDER_PROBLEM_TEXT[session.folder_problem]}"
        for session in _shown_sessions(shown)
        if session.folder_problem is not None
    ]
