from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from herdrmap.core.errors import HostError, HostWriteError
from herdrmap.core.models import (
    AgentStatus,
    Attention,
    FolderProblem,
    HerdMap,
    Place,
    Session,
    Terminal,
    TerminalDetails,
    TerminalState,
    ThreadLink,
)


def make_terminal(
    address: str,
    *,
    name: str | None = None,
    place: Place | None = None,
    cwd: Path = Path("/home/dev/scratch"),
    machine: str | None = None,
    state: TerminalState = TerminalState.LIVE,
    agent: str | None = "claude-code",
    status: AgentStatus = AgentStatus.IDLE,
    parent: str | None = None,
    linked_parent: str | None = None,
    linked_parent_name: str | None = None,
    linked_parent_candidates: list[str] | None = None,
    inbox_thread: str | None = None,
    foreground_argv: list[str] | None = None,
    view_of: str | None = None,
    details: TerminalDetails | None = None,
    marked_orchestrator: bool = False,
) -> Terminal:
    return Terminal(
        address=address,
        name=name,
        place=place,
        cwd=cwd,
        machine=machine,
        state=state,
        agent=agent,
        status=status,
        parent=parent,
        linked_parent=linked_parent,
        linked_parent_name=linked_parent_name,
        linked_parent_candidates=linked_parent_candidates or [],
        inbox_thread=inbox_thread,
        foreground_argv=foreground_argv or [],
        view_of=view_of,
        details=details,
        marked_orchestrator=marked_orchestrator,
    )


def map_sessions(herd_map: HerdMap) -> dict[str, Session]:
    # Every session in the map, wherever it is listed, by address.
    return {
        session.address: session
        for session in [
            *herd_map.home_bases,
            *(session for project in herd_map.projects for session in project.sessions),
            *herd_map.standalone,
            *herd_map.other,
        ]
    }


@dataclass
class FakeTerminalHost:
    # An in-memory TerminalHost; raises `error` instead of listing when one is set.
    # `details` by address; `described` records every list of addresses asked about.
    terminals: list[Terminal] = field(default_factory=list)
    error: HostError | None = None
    details: dict[str, TerminalDetails] = field(default_factory=dict)
    described: list[list[str]] = field(default_factory=list)
    # Every write asked of it, in order; `write_error` makes writes fail instead.
    writes: list[tuple[object, ...]] = field(default_factory=list)
    write_error: HostWriteError | None = None
    started_address: str = "t99"
    # The parent name each set_links or start was given (None: by address), and the
    # outlive_parent each start was given, in order.
    recorded_names: list[str | None] = field(default_factory=list)
    outlive_parent: list[bool] = field(default_factory=list)

    def list_terminals(self) -> list[Terminal]:
        if self.error is not None:
            raise self.error
        return list(self.terminals)

    def describe_terminals(self, addresses: list[str]) -> dict[str, TerminalDetails]:
        self.described.append(list(addresses))
        return {address: self.details[address] for address in addresses if address in self.details}

    def set_links(
        self,
        address: str,
        parent: str | None,
        thread: str | None,
        *,
        parent_name: str | None = None,
    ) -> None:
        self._write(("set_links", address, parent, thread))
        self.recorded_names.append(parent_name)

    def clear_links(self, address: str) -> None:
        self._write(("clear_links", address))

    def start(
        self,
        name: str,
        parent: str,
        cwd: Path,
        argv: list[str],
        thread: str | None,
        *,
        parent_name: str | None = None,
        outlive_parent: bool = True,
    ) -> str:
        self._write(("start", name, parent, cwd, tuple(argv), thread))
        self.recorded_names.append(parent_name)
        self.outlive_parent.append(outlive_parent)
        return self.started_address

    def _write(self, write: tuple[object, ...]) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.writes.append(write)


@dataclass
class FakeBranchReader:
    # Branches and folder problems by folder (None for any other folder); records every folder
    # it is asked about, for each, in the order asked. With `branch_barrier` (or
    # `check_barrier`) each branch read (or folder check) waits there first, so the reads pass
    # only when the barrier's parties are in flight at once; a barrier that times out raises
    # threading.BrokenBarrierError. `failing` folders raise `failure` on their branch read.
    branches: dict[Path, str] = field(default_factory=dict)
    problems: dict[Path, FolderProblem] = field(default_factory=dict)
    calls: list[Path] = field(default_factory=list)
    checked: list[Path] = field(default_factory=list)
    branch_barrier: threading.Barrier | None = None
    check_barrier: threading.Barrier | None = None
    failing: set[Path] = field(default_factory=set)
    failure: Exception = field(default_factory=lambda: RuntimeError("git broke"))

    def current_branch(self, folder: Path) -> str | None:
        self.calls.append(folder)
        if self.branch_barrier is not None:
            self.branch_barrier.wait()
        if folder in self.failing:
            raise self.failure
        return self.branches.get(folder)

    def folder_problem(self, folder: Path) -> FolderProblem | None:
        self.checked.append(folder)
        if self.check_barrier is not None:
            self.check_barrier.wait()
        return self.problems.get(folder)


@dataclass
class FakeAttentionSource:
    # Attention by thread id; records every list of links asked about. With `barrier` each read
    # waits there first, as FakeBranchReader's barriers do.
    attention: dict[str, Attention] = field(default_factory=dict)
    calls: list[list[ThreadLink]] = field(default_factory=list)
    barrier: threading.Barrier | None = None

    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]:
        self.calls.append(list(links))
        if self.barrier is not None:
            self.barrier.wait()
        return {
            link.thread_id: self.attention[link.thread_id]
            for link in links
            if link.thread_id in self.attention
        }


class RecordingHandler(logging.Handler):
    # Keeps every record it is given, for tests that check what was logged.
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
