from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

# The version of the JSON that `herdmap map --json` and `herdmap show --json` print. Bump it
# when a key is removed or changes meaning; adding a key keeps the version.
JSON_SCHEMA_VERSION = 1


class AgentStatus(StrEnum):
    # The agent status a host reports for a terminal. NONE is a program that reports no status
    # (a shell, or an agent that has not reported yet); UNKNOWN absorbs any value the host
    # sends that is not listed, so a new value never breaks a read.
    IDLE = "idle"
    WORKING = "working"
    BLOCKED = "blocked"
    DONE = "done"
    ERROR = "error"
    NONE = "none"
    UNKNOWN = "unknown"


class TerminalState(StrEnum):
    LIVE = "live"
    FINISHED = "finished"


class SessionRole(StrEnum):
    # An orchestrator started live streams and has no live parent of its own; a stream was
    # started by a live session; a standalone session is neither. Terminals that are not live
    # agent sessions (shells, dev servers) are always standalone.
    ORCHESTRATOR = "orchestrator"
    STREAM = "stream"
    STANDALONE = "standalone"


class Place(BaseModel, frozen=True):
    # Where a host shows a terminal in its window: a space (a group of tabs) and a tab. A host
    # without spaces or tabs leaves the terminal's place empty.
    space: str | None = None
    tab: str | None = None


class Terminal(BaseModel, frozen=True):
    # One terminal as a host reports it, in the host's own order. `address` is the host's id
    # for it. `machine` is None for a terminal on this machine and names the other machine
    # otherwise (its folder cannot be read from here). `parent` is the full address of the
    # terminal that started it, as the host adapter resolved it; it may name a terminal that
    # is gone (backend.project_map decides what that means).
    address: str
    name: str | None = None
    place: Place | None = None
    cwd: Path
    machine: str | None = None
    agent: str | None = None
    status: AgentStatus
    state: TerminalState
    parent: str | None = None


class ProjectPlace(BaseModel, frozen=True):
    # Where one terminal sits in the project map: its live parent (None when it has none), its
    # role, and the root of its parent chain (an address) with that root's label.
    parent: str | None
    role: SessionRole
    project: str
    project_root: str


class Session(BaseModel, frozen=True):
    # One terminal in the map, with what herdmap found out about it. `depth` is 0 for a
    # project's orchestrator and for standalone and other terminals, 1 for its streams, 2 for
    # a stream's own streams, and so on. `branch` is read for live local agent sessions only;
    # `goal` is the workset goal of a stream.
    address: str
    name: str | None
    place: Place | None
    cwd: str
    machine: str | None
    agent: str | None
    status: AgentStatus
    state: TerminalState
    role: SessionRole
    parent: str | None
    depth: int
    branch: str | None
    goal: str | None


class Project(BaseModel, frozen=True):
    # An orchestrator and every stream under it, the orchestrator first and streams in tree
    # order (each stream right after its parent).
    label: str
    root: str
    sessions: list[Session]


class HerdMap(BaseModel, frozen=True):
    # `other` holds terminals that are not live agent sessions (shells, dev servers, finished
    # terminals); it is filled only when asked for (`--all`) and is an empty list otherwise.
    version: int = JSON_SCHEMA_VERSION
    projects: list[Project] = Field(default_factory=list)
    standalone: list[Session] = Field(default_factory=list)
    other: list[Session] = Field(default_factory=list)


class ShownProject(BaseModel, frozen=True):
    # `herdmap show` matched a project label.
    version: int = JSON_SCHEMA_VERSION
    kind: Literal["project"] = "project"
    project: Project


class ShownSession(BaseModel, frozen=True):
    # `herdmap show` matched a session address or name. `project` is the label of the
    # project it belongs to, None for a standalone session or other terminal.
    version: int = JSON_SCHEMA_VERSION
    kind: Literal["session"] = "session"
    session: Session
    project: str | None


type ShowResult = ShownProject | ShownSession
