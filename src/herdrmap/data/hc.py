from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel

from herdrmap.core.errors import HostError, HostWriteError
from herdrmap.core.models import AgentStatus, Place, Terminal, TerminalDetails, TerminalState
from herdrmap.utils.config import (
    HOST_DESCRIBE_TIMEOUT_SECONDS,
    HOST_DESCRIBE_WORKERS,
    HOST_LIST_TIMEOUT_SECONDS,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_HC_BINARY = "hc"
_LIVE_STATE = "live"
_LIST_ARGUMENTS = ("ls", "--all", "--json")
# herdrmap's links live in hc labels. hc lists labels only one terminal at a time (`hc get`),
# but `hc ls --label k=v` filters by an exact value, so every linked terminal also carries a
# fixed marker: one filtered listing finds them, then one `hc get` each reads their links.
_LINK_MARKER_LABEL = "herdrmap.linked"
_LINK_MARKER_VALUE = "1"
_PARENT_LABEL = "herdrmap.parent"
_THREAD_LABEL = "herdrmap.inbox-thread"
# hc's "space / tab" label; the space is the part before the separator.
_WHERE_SEPARATOR = " / "
# hc addresses a terminal on another machine as machine/tN; a local one has no slash.
_MACHINE_SEPARATOR = "/"
# hc numbers terminals in base 36 (t9, ta, ..., tz, t10), after a one-letter prefix.
_TERMINAL_NUMBER = re.compile(r"^[a-z]([0-9a-z]+)$")
_TERMINAL_NUMBER_BASE = 36
_MODEL_OPTION = "--model"
# Symbols a program puts before its title (a spinner, a status mark), stripped from the front.
_TITLE_DECORATION_CATEGORIES = frozenset({"So", "Sk", "Zs"})


class HostLinks(BaseModel, frozen=True):
    # The links herdrmap recorded on one terminal: its orchestrator and its Inbox thread.
    parent: str | None = None
    thread: str | None = None


def links_from_labels(labels: object) -> HostLinks:
    if not isinstance(labels, dict):
        return HostLinks()
    return HostLinks(
        parent=_optional_string(labels.get(_PARENT_LABEL)),
        thread=_optional_string(labels.get(_THREAD_LABEL)),
    )


def link_labels(parent: str | None, thread: str | None) -> list[str]:
    # The `k=v` labels that record a link; the marker always, the others when given.
    labels = [f"{_LINK_MARKER_LABEL}={_LINK_MARKER_VALUE}"]
    if parent is not None:
        labels.append(f"{_PARENT_LABEL}={parent}")
    if thread is not None:
        labels.append(f"{_THREAD_LABEL}={thread}")
    return labels


def start_arguments(
    *, name: str, parent: str, cwd: Path, argv: list[str], thread: str | None
) -> list[str]:
    # `hc run` in the background with hc's own parent set (so it ends with its parent, hc's
    # default) and the link labels; on the parent's machine when that is another one.
    labels = [argument for label in link_labels(parent, thread) for argument in ("--label", label)]
    machine = machine_of(parent)
    on_machine = ["--on", machine] if machine is not None else []
    return [
        "run",
        "--bg",
        "--json",
        "--name",
        name,
        "--cwd",
        str(cwd),
        "--parent",
        parent,
        *on_machine,
        *labels,
        "--",
        *argv,
    ]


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


def _listing_entries(listing: str) -> list[object]:
    try:
        document = json.loads(listing)
    except json.JSONDecodeError as e:
        raise HostError(f"hc ls --all --json printed invalid JSON: {e}") from e
    if not isinstance(document, dict) or not isinstance(document.get("terminals"), list):
        raise HostError('hc ls --all --json printed JSON without a "terminals" list')
    return document["terminals"]


def addresses_from_listing(listing: str) -> list[str]:
    return [
        entry["address"]
        for entry in _listing_entries(listing)
        if isinstance(entry, dict) and isinstance(entry.get("address"), str)
    ]


def terminals_from_listing(
    listing: str, links: dict[str, HostLinks] | None = None
) -> list[Terminal]:
    # The terminals in `hc ls --all --json` output ({"terminals": [...], ...}), in hc's address
    # order: hc's own parent resolved to a full address, and herdrmap's link (its parent used
    # exactly as stored: a bare address is local) beside it.
    links = links or {}
    entries = [entry for entry in map(_entry_from, _listing_entries(listing)) if entry is not None]
    addresses = {entry.terminal.address for entry in entries}
    terminals: list[Terminal] = []
    for entry in entries:
        link = links.get(entry.terminal.address, HostLinks())
        terminals.append(
            entry.terminal.model_copy(
                update={
                    "parent": _resolved_parent(entry.terminal, entry.raw_parent, addresses),
                    "linked_parent": link.parent,
                    "inbox_thread": link.thread,
                }
            )
        )
    return sorted(terminals, key=lambda terminal: address_order(terminal.address))


def title_from(raw_title: object) -> str | None:
    # The title a program set for its terminal, without the spinner or status symbols some
    # agents put in front of it.
    title = _optional_string(raw_title)
    if title is None:
        return None
    start = 0
    while start < len(title) and (
        unicodedata.category(title[start]) in _TITLE_DECORATION_CATEGORIES or title[start].isspace()
    ):
        start += 1
    return title[start:].strip() or None


def model_from_argv(argv: object) -> str | None:
    # The value of "--model X" or "--model=X" in a command line; None when it has none.
    if not isinstance(argv, list):
        return None
    arguments = [argument for argument in argv if isinstance(argument, str)]
    for idx, argument in enumerate(arguments):
        if argument == _MODEL_OPTION and idx + 1 < len(arguments):
            return arguments[idx + 1] or None
        if argument.startswith(f"{_MODEL_OPTION}="):
            return argument.removeprefix(f"{_MODEL_OPTION}=") or None
    return None


def details_from_entry(document: object) -> TerminalDetails:
    # Title and model from `hc get <address> --json`. The model comes from the launched
    # command line, else from the foreground program's.
    if not isinstance(document, dict):
        return TerminalDetails()
    foreground = document.get("foreground")
    foreground_argv = foreground.get("argv") if isinstance(foreground, dict) else None
    model = model_from_argv(document.get("argv")) or model_from_argv(foreground_argv)
    return TerminalDetails(title=title_from(document.get("title")), model=model)


class HcTerminalHost:
    # The hc (herdr-core) implementation of TerminalHost. Reads with `hc ls --all --json`
    # (without --all hc leaves finished terminals out), `hc ls --label herdrmap.linked=1` and
    # `hc get` for linked terminals and, for the page, titles. Writes only from `herdrmap link`,
    # `unlink` and `start`: `hc label` and `hc run --bg`.
    def __init__(
        self,
        binary: str = _HC_BINARY,
        timeout: float = HOST_LIST_TIMEOUT_SECONDS,
        describe_timeout: float = HOST_DESCRIBE_TIMEOUT_SECONDS,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._describe_timeout = describe_timeout
        self._link_failure_reported = False

    def _run(self, arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        # One hc command; HostError when hc is missing, hangs or cannot start.
        command = [self._binary, *arguments]
        try:
            return subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=timeout
            )
        except FileNotFoundError as e:
            raise HostError(f"{self._binary} not found on PATH (is herdr-core installed?)") from e
        except subprocess.TimeoutExpired as e:
            raise HostError(f"{' '.join(command)} timed out after {timeout}s") from e
        except OSError as e:
            raise HostError(f"failed to run {self._binary}: {e}") from e

    def _read(self, arguments: list[str]) -> str:
        completed = self._run(arguments, self._timeout)
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "no error output"
            raise HostError(
                f"{self._binary} {' '.join(arguments)} exited with code "
                f"{completed.returncode}: {detail}"
            )
        return completed.stdout

    def list_terminals(self) -> list[Terminal]:
        listing = self._read(list(_LIST_ARGUMENTS))
        terminals = terminals_from_listing(listing, self._links())
        logger.debug(f"hc listed terminals count={len(terminals)}")
        return terminals

    def _links(self) -> dict[str, HostLinks]:
        # herdrmap's links, from the terminals carrying the link marker. A failure here leaves
        # the map without links (logged) rather than failing it.
        marker = f"{_LINK_MARKER_LABEL}={_LINK_MARKER_VALUE}"
        try:
            linked = addresses_from_listing(self._read([*_LIST_ARGUMENTS, "--label", marker]))
        except HostError as e:
            if not self._link_failure_reported:
                self._link_failure_reported = True
                logger.warning(f"herdrmap links could not be read: {e}")
            else:
                logger.debug(f"herdrmap links could not be read: {e}")
            return {}
        if not linked:
            return {}
        with ThreadPoolExecutor(max_workers=min(HOST_DESCRIBE_WORKERS, len(linked))) as executor:
            documents = list(executor.map(self._get, linked))
        return {
            address: links_from_labels(document.get("labels"))
            for address, document in zip(linked, documents, strict=True)
            if isinstance(document, dict)
        }

    def _get(self, address: str) -> object:
        # One terminal's facts, with the per-terminal timeout; None (logged at debug) when hc
        # cannot answer, which leaves that terminal unlinked for this read.
        try:
            completed = self._run(["get", address, "--json"], self._describe_timeout)
        except HostError as e:
            logger.debug(f"hc get {address} failed: {e}")
            return None
        if completed.returncode != 0:
            logger.debug(f"hc get {address} exited with code {completed.returncode}")
            return None
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError:
            logger.debug(f"hc get {address} printed invalid JSON")
            return None

    def _write(self, arguments: list[str]) -> str:
        # A command that changes hc's state; HostWriteError when it fails.
        try:
            completed = self._run(arguments, self._timeout)
        except HostError as e:
            raise HostWriteError(str(e)) from e
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or "no error output"
            raise HostWriteError(
                f"{self._binary} {arguments[0]} exited with code {completed.returncode}: {detail}"
            )
        logger.info(f"hc write: {self._binary} {' '.join(arguments)}")
        return completed.stdout

    def set_links(self, address: str, parent: str | None, thread: str | None) -> None:
        self._write(["label", address, *link_labels(parent, thread)])

    def clear_links(self, address: str) -> None:
        self._write(
            ["label", address, f"{_LINK_MARKER_LABEL}=", f"{_PARENT_LABEL}=", f"{_THREAD_LABEL}="]
        )

    def start(self, name: str, parent: str, cwd: Path, argv: list[str], thread: str | None) -> str:
        output = self._write(
            start_arguments(name=name, parent=parent, cwd=cwd, argv=argv, thread=thread)
        )
        try:
            document = json.loads(output)
        except json.JSONDecodeError as e:
            raise HostWriteError(f"{self._binary} run printed invalid JSON: {e}") from e
        address = document.get("address") if isinstance(document, dict) else None
        if not isinstance(address, str) or not address:
            raise HostWriteError(f"{self._binary} run printed no address")
        return address

    def describe_terminals(self, addresses: list[str]) -> dict[str, TerminalDetails]:
        # One `hc get <address> --json` per terminal, several at once, each with a timeout.
        if not addresses:
            return {}
        workers = min(HOST_DESCRIBE_WORKERS, len(addresses))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            described = list(executor.map(self._describe, addresses))
        return {
            address: details
            for address, details in zip(addresses, described, strict=True)
            if details is not None
        }

    def _describe(self, address: str) -> TerminalDetails | None:
        command = [self._binary, "get", address, "--json"]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=self._describe_timeout,
            )
        except subprocess.TimeoutExpired, OSError:
            logger.debug(f"hc get failed to run address={address}")
            return None
        if completed.returncode != 0:
            logger.debug(f"hc get exited with code {completed.returncode} address={address}")
            return None
        try:
            return details_from_entry(json.loads(completed.stdout))
        except json.JSONDecodeError:
            logger.debug(f"hc get printed invalid JSON address={address}")
            return None
