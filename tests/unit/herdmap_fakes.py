from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from herdmap.core.errors import HostError
from herdmap.core.models import AgentStatus, Place, Terminal, TerminalState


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
    )


@dataclass
class FakeTerminalHost:
    # An in-memory TerminalHost; raises `error` instead of listing when one is set.
    terminals: list[Terminal] = field(default_factory=list)
    error: HostError | None = None

    def list_terminals(self) -> list[Terminal]:
        if self.error is not None:
            raise self.error
        return list(self.terminals)


@dataclass
class FakeBranchReader:
    # Branches by folder (None for any other folder); records every folder it is asked about.
    branches: dict[Path, str] = field(default_factory=dict)
    calls: list[Path] = field(default_factory=list)

    def current_branch(self, folder: Path) -> str | None:
        self.calls.append(folder)
        return self.branches.get(folder)
