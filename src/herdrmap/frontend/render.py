from __future__ import annotations

from typing import assert_never

from herdrmap.core.models import (
    HerdMap,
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


def place_text(place: Place | None) -> str | None:
    if place is None:
        return None
    return " / ".join(part for part in (place.space, place.tab) if part) or None


def _label(session: Session) -> str:
    # The session's name, else where it sits in the host's window, else its folder's name.
    folder_name = session.cwd.rstrip("/").rpartition("/")[2]
    return session.name or place_text(session.place) or folder_name or session.address


def _state(session: Session) -> str:
    # What the agent is doing; a finished terminal says so, whatever it last reported.
    if session.state is TerminalState.FINISHED:
        return session.state.value
    return session.status.value


def _cells(session: Session, depth: int) -> list[str]:
    return [
        f"{_INDENT * depth}{session.address}",
        _label(session),
        session.agent or _MISSING,
        _state(session),
        session.branch or _MISSING,
        session.goal or "",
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


def _session_text(session: Session, project: str | None) -> str:
    row = _cells(session, 0)
    details = [
        ("role", session.role.value),
        ("project", project),
        ("parent", session.parent),
        ("folder", session.cwd),
        ("place", place_text(session.place)),
        ("machine", session.machine),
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
