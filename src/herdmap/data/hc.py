from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from pydantic import BaseModel

from herdmap.core.errors import HostError
from herdmap.core.models import AgentStatus, Place, Terminal, TerminalState
from herdmap.utils.config import HOST_LIST_TIMEOUT_SECONDS
from herdmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_HC_BINARY = "hc"
_LIVE_STATE = "live"
_LIST_ARGUMENTS = ("ls", "--all", "--json")
# hc's "space / tab" label; the space is the part before the separator.
_WHERE_SEPARATOR = " / "
# hc addresses a terminal on another machine as machine/tN; a local one has no slash.
_MACHINE_SEPARATOR = "/"
# hc numbers terminals in base 36 (t9, ta, ..., tz, t10), after a one-letter prefix.
_TERMINAL_NUMBER = re.compile(r"^[a-z]([0-9a-z]+)$")
_TERMINAL_NUMBER_BASE = 36


class _Entry(BaseModel, frozen=True):
    # One `hc ls --all --json` terminal entry, before its parent is resolved.
    terminal: Terminal
    raw_parent: str | None


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _agent_status(raw_status: object) -> AgentStatus:
    # `hc ls` reports status as a flat string and omits it (or sends null or "") for a
    # program that reports none. An unlisted value is UNKNOWN rather than an error.
    if raw_status is None or raw_status == "":
        return AgentStatus.NONE
    if isinstance(raw_status, str):
        try:
            return AgentStatus(raw_status)
        except ValueError:
            return AgentStatus.UNKNOWN
    return AgentStatus.UNKNOWN


def place_from_where(where: str | None) -> Place | None:
    # hc's "space / tab" label as a Place; a label without the separator is a space alone.
    if where is None:
        return None
    space, separator, tab = where.partition(_WHERE_SEPARATOR)
    place = Place(space=space.strip() or None, tab=(tab.strip() or None) if separator else None)
    return None if place.space is None and place.tab is None else place


def machine_of(address: str) -> str | None:
    machine, separator, _number = address.rpartition(_MACHINE_SEPARATOR)
    return machine if separator else None


def address_order(address: str) -> tuple[str, int, int, str]:
    # Addresses in hc's own order: by machine (local first), then by terminal number, so t9
    # comes before t10. An address in another shape sorts after, by its text.
    machine, _separator, local = address.rpartition(_MACHINE_SEPARATOR)
    match = _TERMINAL_NUMBER.match(local)
    if match is None:
        return (machine, 1, 0, local)
    return (machine, 0, int(match.group(1), _TERMINAL_NUMBER_BASE), local)


def _entry_from(raw_entry: object) -> _Entry | None:
    # An entry without an address or a folder cannot be placed, so it is skipped rather than
    # failing the whole listing.
    if not isinstance(raw_entry, dict):
        return None
    address = _optional_string(raw_entry.get("address"))
    cwd = _optional_string(raw_entry.get("cwd"))
    if address is None or cwd is None:
        logger.debug(f"hc entry skipped: no address or cwd address={address}")
        return None
    state = TerminalState.LIVE if raw_entry.get("state") == _LIVE_STATE else TerminalState.FINISHED
    terminal = Terminal(
        address=address,
        name=_optional_string(raw_entry.get("name")),
        place=place_from_where(_optional_string(raw_entry.get("where"))),
        cwd=Path(cwd),
        machine=machine_of(address),
        agent=_optional_string(raw_entry.get("agent")),
        status=_agent_status(raw_entry.get("status")),
        state=state,
    )
    return _Entry(terminal=terminal, raw_parent=_optional_string(raw_entry.get("parent")))


def _resolved_parent(terminal: Terminal, raw_parent: str | None, addresses: set[str]) -> str | None:
    # hc may report a remote terminal's parent without its machine: the parent is then that
    # machine's terminal when one exists, else the local one (a local session that started
    # work on another machine).
    if raw_parent is None:
        return None
    if terminal.machine is not None and machine_of(raw_parent) is None:
        same_machine = f"{terminal.machine}{_MACHINE_SEPARATOR}{raw_parent}"
        if same_machine in addresses:
            return same_machine
    return raw_parent


def terminals_from_listing(listing: str) -> list[Terminal]:
    # The terminals in `hc ls --all --json` output ({"terminals": [...], ...}), in hc's address
    # order, each with its parent resolved to a full address.
    try:
        document = json.loads(listing)
    except json.JSONDecodeError as e:
        raise HostError(f"hc ls --all --json printed invalid JSON: {e}") from e
    if not isinstance(document, dict) or not isinstance(document.get("terminals"), list):
        raise HostError('hc ls --all --json printed JSON without a "terminals" list')
    entries = [entry for entry in map(_entry_from, document["terminals"]) if entry is not None]
    addresses = {entry.terminal.address for entry in entries}
    terminals = [
        entry.terminal.model_copy(
            update={"parent": _resolved_parent(entry.terminal, entry.raw_parent, addresses)}
        )
        for entry in entries
    ]
    return sorted(terminals, key=lambda terminal: address_order(terminal.address))


class HcTerminalHost:
    # The hc (herdr-core) implementation of TerminalHost. Runs only `hc ls --all --json`:
    # without --all hc leaves finished terminals out (it only counts them), and herdmap needs
    # them for `map --all` and `show`.
    def __init__(
        self, binary: str = _HC_BINARY, timeout: float = HOST_LIST_TIMEOUT_SECONDS
    ) -> None:
        self._binary = binary
        self._timeout = timeout

    def list_terminals(self) -> list[Terminal]:
        command = [self._binary, *_LIST_ARGUMENTS]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=self._timeout
            )
        except FileNotFoundError as e:
            raise HostError(f"{self._binary} not found on PATH (is herdr-core installed?)") from e
        except subprocess.TimeoutExpired as e:
            raise HostError(
                f"{self._binary} ls --all --json timed out after {self._timeout}s"
            ) from e
        except OSError as e:
            raise HostError(f"failed to run {self._binary}: {e}") from e
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "no error output"
            raise HostError(
                f"{self._binary} ls --all --json exited with code {completed.returncode}: {detail}"
            )
        terminals = terminals_from_listing(completed.stdout)
        logger.debug(f"hc listed terminals count={len(terminals)}")
        return terminals
