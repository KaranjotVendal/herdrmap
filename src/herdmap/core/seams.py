from __future__ import annotations

from pathlib import Path
from typing import Protocol

from herdmap.core.models import Terminal


class TerminalHost(Protocol):
    # A program that runs terminals and can list them. Read-only here: herdmap never starts,
    # stops or messages a terminal through it. An adapter returns terminals in the host's
    # natural order (it decides cycle cuts and listing order), resolves each parent to a full
    # address, and raises HostError when the host cannot be read.
    def list_terminals(self) -> list[Terminal]: ...


class BranchReader(Protocol):
    # The checked-out branch of a local folder; None outside a repository, on a detached HEAD,
    # or when the read fails or times out.
    def current_branch(self, folder: Path) -> str | None: ...
