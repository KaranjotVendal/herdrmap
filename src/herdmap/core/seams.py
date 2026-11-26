from __future__ import annotations

from pathlib import Path
from typing import Protocol

from herdmap.core.models import Attention, Terminal, TerminalDetails, ThreadLink


class TerminalHost(Protocol):
    # A program that runs terminals and can list them. Read-only here: herdmap never starts,
    # stops or messages a terminal through it. An adapter returns terminals in the host's
    # natural order (it decides cycle cuts and listing order), resolves each parent to a full
    # address, and raises HostError when the host cannot be read.
    def list_terminals(self) -> list[Terminal]: ...

    # Title and model for each of `addresses` the host can describe; a terminal it cannot
    # describe (or that fails or times out) is left out. Never raises for one terminal.
    def describe_terminals(self, addresses: list[str]) -> dict[str, TerminalDetails]: ...


class BranchReader(Protocol):
    # The checked-out branch of a local folder; None outside a repository, on a detached HEAD,
    # or when the read fails or times out.
    def current_branch(self, folder: Path) -> str | None: ...


class AttentionSource(Protocol):
    # What each linked thread asks of the person, by thread id. A thread whose source could
    # not be read (a failure, a timeout, a missing program) is left out, which the page shows
    # as unknown attention. Never raises.
    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]: ...
