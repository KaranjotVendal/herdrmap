from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

# The version of the JSON that `herdrmap map --json`, `show --json`, `link`, `unlink` and
# `start --json` and the page's graph.json print. Bump it when a key is removed or changes
# meaning; adding a key keeps the version. 2: needs_you also covers an agent that is blocked or
# hit an error, `agent` can name the agent running in a shell's foreground, and `role` has the
# value "view". 3: `attention.open_questions` leaves out action items (they are only in
# `actions`), and `link`'s `parent` is null when only --thread was given. The JSON is a public
# contract: within a version, changes are additive only (the badge's `short` and `detail` were
# added within 3).
JSON_SCHEMA_VERSION = 3
# How many days without a commit make a pushed, unfinished worktree branch stale, unless the
# config sets worktree_stale_days.
WORKTREE_STALE_DAYS_DEFAULT = 30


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
    # A HOME_BASE is a marked orchestrator (marked by its host) that started at least one
    # other marked orchestrator; it is in no project. An orchestrator is any other marked one
    # (even with a parent), or has no parent (or a home base as parent) and started live
    # sessions; a stream has a live parent other than a home base and is not marked; a
    # standalone session is none of these (a one-off a home base started included). A VIEW is a terminal that
    # only shows another session (Terminal.view_of): never a stream, never a parent. Other
    # terminals that are not live agent sessions (shells, dev servers) are standalone.
    ORCHESTRATOR = "orchestrator"
    STREAM = "stream"
    STANDALONE = "standalone"
    VIEW = "view"
    HOME_BASE = "home_base"


class NeedsYouReason(StrEnum):
    # Why a session needs the person, the first that applies: its agent says it is BLOCKED or
    # hit an ERROR, or its Inbox thread has an OPEN_QUESTION or an OPEN_ACTION.
    BLOCKED = "blocked"
    ERROR = "error"
    OPEN_QUESTION = "open_question"
    OPEN_ACTION = "open_action"


class FolderProblem(StrEnum):
    # What is wrong with a session's local folder: it is MISSING, or it still points into a git
    # repository (a .git entry at or above it) that git can no longer read, so it is NOT A WORK
    # TREE any more (a removed or pruned worktree). A folder that was never in a repository has
    # no problem.
    MISSING = "missing"
    NOT_A_WORK_TREE = "not_a_work_tree"


class Place(BaseModel, frozen=True):
    # Where a host shows a terminal in its window: a space (a group of tabs) and a tab. A host
    # without spaces or tabs leaves the terminal's place empty.
    space: str | None = None
    tab: str | None = None


class TerminalDetails(BaseModel, frozen=True):
    # What a host can tell about one terminal beyond its listing: the title its program set
    # and the model it was started with. Either is None when the host does not know it.
    title: str | None = None
    model: str | None = None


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
    # What a herdrmap link records for it (`herdrmap link`, `start`): its orchestrator's full
    # address exactly as stored, the orchestrator's name when the link recorded one (as the host
    # stores it), the live terminals that name matches on the orchestrator's machine (full
    # addresses in the host's order, never this terminal), and its Inbox thread.
    # backend.project_map.effective_parent decides which wins over `parent`.
    linked_parent: str | None = None
    linked_parent_name: str | None = None
    linked_parent_candidates: list[str] = Field(default_factory=list)
    inbox_thread: str | None = None
    # The host's key=value labels on the terminal ({} when the host has none or did not say),
    # and the command line of the program running in its foreground right now ([] when
    # unknown). The foreground program can differ from `agent`: a shell that resumed an agent.
    labels: dict[str, str] = Field(default_factory=dict)
    foreground_argv: list[str] = Field(default_factory=list)
    # The session this terminal only shows (a view tab), as the host names it (an address or a
    # name); None for any other terminal. The adapter decides what a view is.
    view_of: str | None = None
    # Its title and model when the listing already told them (None: ask describe_terminals).
    details: TerminalDetails | None = None
    # True when the host marks it as an orchestrator (the adapter decides how).
    marked_orchestrator: bool = False


class Workset(BaseModel, frozen=True):
    # What herdrmap reads from a session's workset file: its goal, its Inbox thread id and
    # the name of the session its "Parent:" line names.
    goal: str | None = None
    inbox_thread: str | None = None
    parent_name: str | None = None


class FoundWorkset(BaseModel, frozen=True):
    # A session's goal, Inbox thread and workset parent (the name its "Parent:" line names),
    # each from the first workset that has it, and the folder the thread came from (None
    # without a thread).
    goal: str | None = None
    inbox_thread: str | None = None
    inbox_folder: Path | None = None
    workset_parent: str | None = None


class ThreadLink(BaseModel, frozen=True):
    # A session's linked Inbox thread and the project folder the thread belongs to.
    thread_id: str
    folder: Path


class Attention(BaseModel, frozen=True):
    # What a thread asks of the person: open questions (action items not included) and open
    # action items.
    open_questions: int
    actions: int

    @property
    def needs_you(self) -> bool:
        return self.open_questions > 0 or self.actions > 0


class ProjectFolder(BaseModel, frozen=True):
    # The folder a project is grouped by: a path on this machine (machine None) or on another
    # machine, so equal paths on two machines are two folders.
    machine: str | None = None
    path: Path


class ProjectPlace(BaseModel, frozen=True):
    # Where one terminal sits in the project map: its live parent (None when it has none, and
    # possibly in another project), its role, its depth inside its project's tree (0 at a top
    # and outside a project), and the session that coordinates it (the nearest orchestrator or
    # home base at or above it, else the top of its parent chain; its folder holds the older
    # docs/streams worksets and a linked thread). A session in a project has its project's
    # folder, label and root; the others (standalone, home base, view, other) have None.
    parent: str | None
    role: SessionRole
    depth: int = 0
    coordinator: str
    project: ProjectFolder | None = None
    project_label: str | None = None
    project_root: str | None = None


class Session(BaseModel, frozen=True):
    # One terminal in the map, with what herdrmap found out about it. `depth` is its depth
    # inside its project's tree: 0 at a top of the tree (an orchestrator, or a stream whose
    # parent is in another project) and for home bases, standalone and other terminals, 1 for
    # the sessions under a top, and so on. `branch` is read for live local agent sessions only;
    # `goal` is the session's workset goal.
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
    # The stream's Inbox thread id from its workset's "Inbox thread:" line, and the local
    # folder whose workset named it (the thread's project); both None without a link.
    inbox_thread: str | None = None
    inbox_folder: str | None = None
    # The session name its workset's "Parent:" line names. It sets `parent` only when neither
    # a herdrmap link nor the host names a live parent, and exactly one live agent session
    # has that name.
    workset_parent: str | None = None
    # What the thread asks of the person (None without a thread, when it could not be read or
    # attention was not read), and why the session needs the person, if it does.
    attention: Attention | None = None
    needs_you: NeedsYouReason | None = None
    # The session this terminal only shows (role VIEW), else None.
    view_of: str | None = None
    # What is wrong with its local folder, checked for live agent sessions on this machine.
    folder_problem: FolderProblem | None = None
    # What plugins found out about this session, by plugin name (for example "worktree").
    # Additive: a plugin's keys may grow without a JSON version change.
    extras: dict[str, JsonValue] = Field(default_factory=dict)


class Project(BaseModel, frozen=True):
    # The sessions of one folder (a repository's main folder, so its worktrees count toward
    # it): each top of its tree (in the host's order) followed by the sessions under it, each
    # right after its parent. `label` is the folder's name; `root` is its one orchestrator,
    # else its first top; `folder` is the folder's path on `machine` (None: this machine).
    label: str
    root: str
    sessions: list[Session]
    folder: str = ""
    machine: str | None = None


class HerdMap(BaseModel, frozen=True):
    # `other` holds terminals that are not live agent sessions (shells, dev servers, finished
    # terminals); it is filled only when asked for (`--all`) and is an empty list otherwise.
    # `home_bases` holds the home-base sessions, which are in no project.
    version: int = JSON_SCHEMA_VERSION
    home_bases: list[Session] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    standalone: list[Session] = Field(default_factory=list)
    other: list[Session] = Field(default_factory=list)


class ShownProject(BaseModel, frozen=True):
    # `herdrmap show` matched a project label.
    version: int = JSON_SCHEMA_VERSION
    kind: Literal["project"] = "project"
    project: Project


class ShownSession(BaseModel, frozen=True):
    # `herdrmap show` matched a session address or name. `project` is the label of the
    # project it belongs to, None for a home base, a standalone session or other terminal.
    version: int = JSON_SCHEMA_VERSION
    kind: Literal["session"] = "session"
    session: Session
    project: str | None


type ShowResult = ShownProject | ShownSession


class LinkResult(BaseModel, frozen=True):
    # What `herdrmap link` set (or `unlink` cleared: both None).
    version: int = JSON_SCHEMA_VERSION
    address: str
    parent: str | None
    inbox_thread: str | None


class StartResult(BaseModel, frozen=True):
    # The terminal `herdrmap start` started.
    version: int = JSON_SCHEMA_VERSION
    address: str
    name: str
    parent: str
    cwd: str
    # False when it was started to end with its orchestrator (--end-with-orchestrator).
    outlives_orchestrator: bool


class BadgeTone(StrEnum):
    # How a card badge is coloured: NEUTRAL (grey), GOOD (green), WARN (amber).
    NEUTRAL = "neutral"
    GOOD = "good"
    WARN = "warn"


class Badge(BaseModel, frozen=True):
    # A short card label. A plugin may also split it into `short` (the part the page may
    # shorten, with an ellipsis) and `detail` (the part that must stay readable): the page then
    # draws "<short> · <detail>" and only ever shortens `short`; without both it draws `label`.
    # Both are additive (version 3 readers ignore them); `label` always holds the whole text.
    label: str
    tone: BadgeTone = BadgeTone.NEUTRAL
    short: str | None = None
    detail: str | None = None


class PluginContribution(BaseModel, frozen=True):
    # What one plugin adds, by session address: JSON-ready details (shown under the session's
    # `extras` keyed by the plugin's name) and card badges.
    extras: dict[str, JsonValue] = Field(default_factory=dict)
    badges: dict[str, list[Badge]] = Field(default_factory=dict)


class Settings(BaseModel, frozen=True):
    # The user's config file. `plugins` names the enabled plugins; None enables every
    # installed one. `worktree_roots` are folders whose repos the worktree plugin scans. The
    # plugin also scans the terminal app's own worktree folder unless
    # `scan_app_worktree_folder` is False; `app_worktree_folder` overrides where that is.
    # `worktree_fetch` True makes `worktree ls` fetch by default (--no-fetch still skips it).
    # `worktree_trunks` names a repository's trunk (a branch, "origin/release-2" or
    # "release-2") by its main worktree's path, overriding the worked-out one.
    # `worktree_stale_days`: a pushed, unfinished branch with no commit for this many days is
    # stale (at least 1). `worktree_rebuildable`: names or simple fnmatch patterns of ignored
    # files that can be rebuilt, added to the plugin's own list.
    plugins: list[str] | None = None
    worktree_roots: list[Path] = Field(default_factory=list)
    scan_app_worktree_folder: bool = True
    app_worktree_folder: Path | None = None
    worktree_fetch: bool = False
    worktree_trunks: dict[Path, str] = Field(default_factory=dict)
    worktree_stale_days: int = Field(default=WORKTREE_STALE_DAYS_DEFAULT, ge=1)
    worktree_rebuildable: list[str] = Field(default_factory=list)


class CardKind(StrEnum):
    # A HEAD has live agent children; any other session is a THREAD.
    HEAD = "head"
    THREAD = "thread"


class CardStatusKind(StrEnum):
    # One status per card, the first that applies in this order: NEEDS_YOU (its agent is
    # blocked or hit an error, or its Inbox thread has open questions or actions), BUILDING (its agent is working), WAITING (a HEAD with at
    # least one live agent child that is not done), then IDLE or DONE from the agent status.
    # A HEAD whose children are all done is not waiting: it shows its own IDLE or DONE.
    NEEDS_YOU = "needs_you"
    BUILDING = "building"
    WAITING = "waiting"
    IDLE = "idle"
    DONE = "done"


class CardStatus(BaseModel, frozen=True):
    # For WAITING, `done_children` of `live_children` live agent children are done; both are
    # None for every other status. `reason` says why for NEEDS_YOU and is None otherwise.
    kind: CardStatusKind
    done_children: int | None = None
    live_children: int | None = None
    reason: NeedsYouReason | None = None


class Card(BaseModel, frozen=True):
    # One session on the page. `unblocks` counts the HEADs above it that are WAITING.
    # `attention` is None when the session has no linked thread or its thread could not be
    # read; `project` is None for a home base or a standalone session. `started_by` names
    # (by name, else address) a parent that is not a card of the same project, else None.
    address: str
    kind: CardKind
    title: str
    agent: str | None
    model: str | None
    status: CardStatus
    unblocks: int
    project: str | None
    parent: str | None
    depth: int
    inbox_thread: str | None
    attention: Attention | None
    # Short labels plugins put on the card, in plugin order.
    badges: list[Badge] = Field(default_factory=list)
    started_by: str | None = None


class EdgeStyle(StrEnum):
    # SOLID runs from a parent down to a THREAD child; DASHED runs from a HEAD child up to its
    # parent (a head waiting on a head).
    SOLID = "solid"
    DASHED = "dashed"


class Edge(BaseModel, frozen=True):
    source: str
    target: str
    style: EdgeStyle


class GraphProject(BaseModel, frozen=True):
    # One project's cards in tree order (each card right after its parent) and its edges.
    label: str
    root: str
    cards: list[Card]
    edges: list[Edge]


class SessionGraph(BaseModel, frozen=True):
    # The page's data, served as /graph.json. Home bases are drawn before the projects;
    # standalone sessions are a separate group that the page hides unless asked.
    version: int = JSON_SCHEMA_VERSION
    home_bases: list[Card] = Field(default_factory=list)
    projects: list[GraphProject] = Field(default_factory=list)
    standalone: list[Card] = Field(default_factory=list)
