from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from herdmap.core.models import (
    Attention,
    PluginContribution,
    Settings,
    Terminal,
    TerminalDetails,
    ThreadLink,
)

if TYPE_CHECKING:
    import typer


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


@runtime_checkable
class Plugin(Protocol):
    # An add-on found through the "herdmap.plugins" entry point group; the entry point names a
    # factory called with the user's Settings. `name` keys its session extras and its command
    # group (`herdmap <name> ...`). `contribute` gets every terminal the host lists, in the
    # host's order; it may raise, and herdmap then skips the plugin with a warning.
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
