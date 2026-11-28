from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from herdrmap.core.models import (
    Attention,
    FolderProblem,
    PluginContribution,
    Settings,
    Terminal,
    TerminalDetails,
    ThreadLink,
)

if TYPE_CHECKING:
    import typer


class TerminalHost(Protocol):
    # A program that runs terminals and can list them. Read-only here: herdrmap never starts,
    # stops or messages a terminal through it. An adapter returns terminals in the host's
    # natural order (it decides cycle cuts and listing order), resolves each parent to a full
    # address, and raises HostError when the host cannot be read. It fills each terminal's
    # labels, foreground program and view_of when the host can tell them.
    def list_terminals(self) -> list[Terminal]: ...

    # Title and model for each of `addresses` the host can describe; a terminal it cannot
    # describe (or that fails or times out) is left out. Never raises for one terminal.
    def describe_terminals(self, addresses: list[str]) -> dict[str, TerminalDetails]: ...

    # The only writes, for `herdrmap link`, `unlink` and `start`; each raises HostWriteError
    # when the host refuses or fails. A link records a terminal's orchestrator and Inbox thread
    # (None leaves that one as it is); `list_terminals` then reports the linked parent as
    # Terminal.parent, over the host's own, and the thread as Terminal.inbox_thread. A host
    # without labels (Rex) keeps them in a links file of its own.
    def set_links(self, address: str, parent: str | None, thread: str | None) -> None: ...

    def clear_links(self, address: str) -> None: ...

    # Starts `argv` in a new terminal named `name` in `cwd`, under `parent` (it ends when the
    # parent ends) and linked to it and to `thread`; returns the new terminal's address.
    def start(
        self, name: str, parent: str, cwd: Path, argv: list[str], thread: str | None
    ) -> str: ...


class BranchReader(Protocol):
    # The checked-out branch of a local folder; None outside a repository, on a detached HEAD,
    # or when the read fails or times out.
    def current_branch(self, folder: Path) -> str | None: ...

    # What is wrong with a local folder (gone, or no longer a git work tree); None when nothing
    # is, when it was never in a repository, or when the read fails or times out. Read only.
    def folder_problem(self, folder: Path) -> FolderProblem | None: ...


class AttentionSource(Protocol):
    # What each linked thread asks of the person, by thread id. A thread whose source could
    # not be read (a failure, a timeout, a missing program) is left out, which the page shows
    # as unknown attention. Never raises.
    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]: ...


@runtime_checkable
class Plugin(Protocol):
    # An add-on found through the "herdrmap.plugins" entry point group; the entry point names a
    # factory called with the user's Settings. `name` keys its session extras and its command
    # group (`herdrmap <name> ...`). `contribute` gets every terminal the host lists, in the
    # host's order; it may raise, and herdrmap then skips the plugin with a warning.
    @property
    def name(self) -> str: ...

    def contribute(self, terminals: list[Terminal]) -> PluginContribution: ...

    # The plugin's Typer sub-app, or None when it adds no commands.
    def command_group(self) -> typer.Typer | None: ...


type PluginFactory = Callable[[Settings], Plugin]


@dataclass(frozen=True)
class CommandContext:
    # What every command, plugin commands included, finds as its Typer context object
    # (`context.find_object(CommandContext)`): the terminal host the person chose with --host.
    open_host: Callable[[], TerminalHost]
