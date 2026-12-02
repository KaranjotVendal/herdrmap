from __future__ import annotations

import json
import re
import subprocess
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path, PurePosixPath

from pydantic import BaseModel

from herdrmap.core.errors import HostError, HostWriteError
from herdrmap.core.models import AgentStatus, Place, Terminal, TerminalDetails, TerminalState
from herdrmap.utils.config import (
    HOST_DESCRIBE_TIMEOUT_SECONDS,
    HOST_DESCRIBE_WORKERS,
    HOST_LIST_TIMEOUT_SECONDS,
    HOST_SNAPSHOT_TIMEOUT_SECONDS,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_HC_BINARY = "hc"
# The program a foreground `hc attach` command line starts with (its basename).
_ATTACH_PROGRAM = "hc"
_LIVE_STATE = "live"
# The first line `hc events --json` prints is a snapshot of every terminal here and on
# connected machines, finished ones too, with labels, argv, foreground and title
# ({"seq": N, "terminals": [...]}, hc's SubscribeResult). herdrmap reads that one line and
# stops the command.
_SNAPSHOT_ARGUMENTS = ("events", "--json")
# The fallback when the snapshot cannot be read. `hc ls` carries no labels, but
# `hc ls --label k=v` filters by an exact value, so every linked terminal also carries a fixed
# marker: one filtered listing finds them, then one `hc get` each reads their links.
_LIST_ARGUMENTS = ("ls", "--all", "--json")
_PROCESS_STOP_TIMEOUT_SECONDS = 2.0
_LINK_MARKER_LABEL = "herdrmap.linked"
_LINK_MARKER_VALUE = "1"
_PARENT_LABEL = "herdrmap.parent"
_PARENT_NAME_LABEL = "herdrmap.parent-name"
_THREAD_LABEL = "herdrmap.inbox-thread"
_OUTLIVE_PARENT_OPTION = "--outlive-parent"
# hc's "space / tab" label; the space is the part before the separator. The snapshot carries
# it as the `where` label, `hc ls` as a field of the same name.
_WHERE_SEPARATOR = " / "
_WHERE_KEY = "where"
# A view tab: a terminal labelled view-of=<stream>, or one whose foreground program is
# `hc attach <terminal>` (it shows that terminal; hc reports the viewed program's status).
_VIEW_OF_LABEL = "view-of"
# An orchestrator says so with this label (the pan session convention). Only the snapshot
# carries labels, so the `hc ls` fallback never marks one.
_ROLE_LABEL = "pan.role"
_ORCHESTRATOR_ROLE = "orchestrator"
_ATTACH_COMMAND = "attach"
_OPTIONS_WITH_A_VALUE = frozenset({"--history"})
# hc addresses a terminal on another machine as machine/tN; a local one has no slash.
_MACHINE_SEPARATOR = "/"
# hc numbers terminals in base 36 (t9, ta, ..., tz, t10), after a one-letter prefix.
_TERMINAL_NUMBER = re.compile(r"^[a-z]([0-9a-z]+)$")
_TERMINAL_NUMBER_BASE = 36
_MODEL_OPTION = "--model"
# Symbols a program puts before its title (a spinner, a status mark), stripped from the front.
_TITLE_DECORATION_CATEGORIES = frozenset({"So", "Sk", "Zs"})


class HostLinks(BaseModel, frozen=True):
    # The links herdrmap recorded on one terminal: its orchestrator's address, its name when
    # it was recorded by name (`machine/name` for another machine), and its Inbox thread.
    parent: str | None = None
    parent_name: str | None = None
    thread: str | None = None


def links_from_labels(labels: object) -> HostLinks:
    if not isinstance(labels, dict):
        return HostLinks()
    return HostLinks(
        parent=_optional_string(labels.get(_PARENT_LABEL)),
        parent_name=_optional_string(labels.get(_PARENT_NAME_LABEL)),
        thread=_optional_string(labels.get(_THREAD_LABEL)),
    )


def parent_name_label_value(parent: str, parent_name: str | None) -> str:
    # What herdrmap.parent-name holds: the orchestrator's name, with its machine in front for
    # one on another machine (`build-box/box-lead`), as an address has it; a bare name is
    # local. Empty without a name, which removes the label.
    if parent_name is None:
        return ""
    machine = machine_of(parent)
    return parent_name if machine is None else f"{machine}{_MACHINE_SEPARATOR}{parent_name}"


def link_labels(
    parent: str | None,
    thread: str | None,
    *,
    parent_name: str | None = None,
    removes_old_name: bool = True,
) -> list[str]:
    # The `k=v` labels that record a link; the marker always, the others when given. A parent
    # sets its address, and its name when given; without one, `removes_old_name` sets an
    # empty name, which removes one an earlier link recorded (a new terminal has none).
    labels = [f"{_LINK_MARKER_LABEL}={_LINK_MARKER_VALUE}"]
    if parent is not None:
        labels.append(f"{_PARENT_LABEL}={parent}")
        if parent_name is not None or removes_old_name:
            labels.append(f"{_PARENT_NAME_LABEL}={parent_name_label_value(parent, parent_name)}")
    if thread is not None:
        labels.append(f"{_THREAD_LABEL}={thread}")
    return labels


def start_arguments(
    *,
    name: str,
    parent: str,
    cwd: Path,
    argv: list[str],
    thread: str | None,
    parent_name: str | None = None,
    outlive_parent: bool = True,
) -> list[str]:
    # `hc run` in the background with hc's own parent set and the link labels; on the
    # parent's machine when that is another one. With `outlive_parent` it passes
    # --outlive-parent, so the terminal keeps running when its parent's program ends; without
    # it, it ends with its parent (hc's default).
    labels = [
        argument
        for label in link_labels(parent, thread, parent_name=parent_name, removes_old_name=False)
        for argument in ("--label", label)
    ]
    machine = machine_of(parent)
    on_machine = ["--on", machine] if machine is not None else []
    outlive = [_OUTLIVE_PARENT_OPTION] if outlive_parent else []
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
        *outlive,
        *on_machine,
        *labels,
        "--",
        *argv,
    ]


class _Entry(BaseModel, frozen=True):
    # One terminal entry (from the snapshot or `hc ls --all --json`), before its parent is
    # resolved.
    terminal: Terminal
    raw_parent: str | None


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _agent_status(raw_status: object) -> AgentStatus:
    # `hc ls` reports status as a flat string, the snapshot as a record whose `state` is that
    # word; both omit it (or send null or "") for a program that reports none. An unlisted
    # value is UNKNOWN rather than an error.
    if isinstance(raw_status, dict):
        raw_status = raw_status.get("state")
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


def _string_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _string_labels(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        key: text for key, text in value.items() if isinstance(key, str) and isinstance(text, str)
    }


def program_name(argv: list[str]) -> str | None:
    # The basename of a command line's program; None for an empty one.
    if not argv or not argv[0]:
        return None
    return PurePosixPath(argv[0]).name or None


def _snapshot_agent(raw_status: object, argv: list[str]) -> str | None:
    # What `hc ls` calls the terminal's agent: the app its status record names, else the
    # basename of the program it was started with.
    if isinstance(raw_status, dict):
        app = _optional_string(raw_status.get("app"))
        if app is not None:
            return app
    return program_name(argv)


def attach_target(foreground_argv: list[str]) -> str | None:
    # The terminal `hc attach [options] <terminal>` shows; None for any other command line.
    if program_name(foreground_argv) != _ATTACH_PROGRAM or len(foreground_argv) < 2:
        return None
    if foreground_argv[1] != _ATTACH_COMMAND:
        return None
    arguments = iter(foreground_argv[2:])
    for argument in arguments:
        if argument in _OPTIONS_WITH_A_VALUE:
            next(arguments, None)
        elif not argument.startswith("-"):
            return argument
    return None


def is_marked_orchestrator(labels: dict[str, str]) -> bool:
    return labels.get(_ROLE_LABEL) == _ORCHESTRATOR_ROLE


def view_of(labels: dict[str, str], foreground_argv: list[str]) -> str | None:
    # The session a view tab shows: its view-of label, else what its `hc attach` attaches to.
    return _optional_string(labels.get(_VIEW_OF_LABEL)) or attach_target(foreground_argv)


def _snapshot_entry_from(raw_entry: object) -> _Entry | None:
    # One snapshot terminal (hc's Terminal schema): labels carry the herdrmap links and the
    # `where` label, `status` is a record, and `agent` is derived as `hc ls` derives it.
    if not isinstance(raw_entry, dict):
        return None
    address = _optional_string(raw_entry.get("address"))
    cwd = _optional_string(raw_entry.get("cwd"))
    if address is None or cwd is None:
        logger.debug(f"hc snapshot entry skipped: no address or cwd address={address}")
        return None
    labels = _string_labels(raw_entry.get("labels"))
    argv = _string_list(raw_entry.get("argv"))
    foreground = raw_entry.get("foreground")
    foreground_argv = _string_list(foreground.get("argv")) if isinstance(foreground, dict) else []
    raw_status = raw_entry.get("status")
    links = links_from_labels(labels)
    terminal = Terminal(
        address=address,
        name=_optional_string(raw_entry.get("name")),
        place=place_from_where(_optional_string(labels.get(_WHERE_KEY))),
        cwd=Path(cwd),
        machine=machine_of(address),
        agent=_snapshot_agent(raw_status, argv),
        status=_agent_status(raw_status),
        state=TerminalState.LIVE
        if raw_entry.get("state") == _LIVE_STATE
        else TerminalState.FINISHED,
        linked_parent=links.parent,
        linked_parent_name=links.parent_name,
        inbox_thread=links.thread,
        labels=labels,
        foreground_argv=foreground_argv,
        view_of=view_of(labels, foreground_argv),
        details=details_from_entry(raw_entry),
        marked_orchestrator=is_marked_orchestrator(labels),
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


def _live_names(terminals: list[Terminal]) -> dict[tuple[str | None, str], list[str]]:
    # The addresses of the live terminals with a name, by machine (None: this one) and name.
    live_names: dict[tuple[str | None, str], list[str]] = {}
    for terminal in terminals:
        if terminal.state is TerminalState.LIVE and terminal.name is not None:
            live_names.setdefault((terminal.machine, terminal.name), []).append(terminal.address)
    return live_names


def _name_candidates(
    terminal: Terminal, live_names: dict[tuple[str | None, str], list[str]]
) -> list[str]:
    # The live terminals a herdrmap.parent-name label names, other than the one carrying it:
    # the name, with the orchestrator's machine in front for another machine (a bare name is
    # local), matched on that machine only. The backend picks among them.
    if terminal.linked_parent_name is None:
        return []
    machine, _separator, name = terminal.linked_parent_name.rpartition(_MACHINE_SEPARATOR)
    return [
        address
        for address in live_names.get((machine or None, name), [])
        if address != terminal.address
    ]


def _resolved_terminals(entries: list[_Entry]) -> list[Terminal]:
    # The entries' terminals in hc's address order, each parent resolved to a full address and
    # each link recorded by name given the live terminals that carry the name.
    addresses = {entry.terminal.address for entry in entries}
    live_names = _live_names(
        sorted(
            (entry.terminal for entry in entries),
            key=lambda terminal: address_order(terminal.address),
        )
    )
    terminals = [
        entry.terminal.model_copy(
            update={
                "parent": _resolved_parent(entry.terminal, entry.raw_parent, addresses),
                "linked_parent_candidates": _name_candidates(entry.terminal, live_names),
            }
        )
        for entry in entries
    ]
    return sorted(terminals, key=lambda terminal: address_order(terminal.address))


def terminals_from_listing(
    listing: str, links: dict[str, HostLinks] | None = None
) -> list[Terminal]:
    # The terminals in `hc ls --all --json` output ({"terminals": [...], ...}), in hc's address
    # order: hc's own parent resolved to a full address, and herdrmap's link beside it (its
    # address exactly as stored, a bare one local, and the live terminals its name matches).
    links = links or {}
    entries: list[_Entry] = []
    for entry in map(_entry_from, _listing_entries(listing)):
        if entry is None:
            continue
        link = links.get(entry.terminal.address, HostLinks())
        linked = entry.terminal.model_copy(
            update={
                "linked_parent": link.parent,
                "linked_parent_name": link.parent_name,
                "inbox_thread": link.thread,
            }
        )
        entries.append(entry.model_copy(update={"terminal": linked}))
    return _resolved_terminals(entries)


def snapshot_from_line(line: str) -> list[Terminal] | None:
    # The terminals in the first line of `hc events --json`, in hc's address order, each with
    # its title and model; None when it is not a snapshot (invalid JSON, or an object without
    # an integer "seq" and a "terminals" list).
    try:
        document = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(document, dict):
        return None
    sequence = document.get("seq")
    raw_terminals = document.get("terminals")
    if not isinstance(sequence, int) or isinstance(sequence, bool):
        return None
    if not isinstance(raw_terminals, list):
        return None
    entries = [entry for entry in map(_snapshot_entry_from, raw_terminals) if entry is not None]
    return _resolved_terminals(entries)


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


class LineFailure(StrEnum):
    # Why first_line got no line: the command could not START, printed nothing before it ENDED,
    # or TIMED_OUT.
    START = "start"
    ENDED = "ended"
    TIMED_OUT = "timed_out"


def first_line(command: list[str], timeout: float) -> str | LineFailure:
    # The first line `command` prints, read within `timeout`; the command is then stopped
    # (killed and reaped) on every path, so nothing is left running. A LineFailure when it
    # cannot start, prints no full line before it ends, or takes too long. The pipe is closed
    # only once the reader is done: a helper that inherited the command's stdout can keep the
    # reader blocked after the command is gone, and closing under it would block too, so that
    # reader is left to its daemon thread.
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as e:
        logger.debug(f"{command[0]} failed to start: {e}")
        return LineFailure.START
    stream = process.stdout
    if stream is None:
        _stop(process)
        return LineFailure.START
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.append(stream.readline()), daemon=True)
    timed_out = True
    try:
        reader.start()
        reader.join(timeout)
        timed_out = reader.is_alive()
    finally:
        _stop(process)
        reader.join(_PROCESS_STOP_TIMEOUT_SECONDS)
        if reader.is_alive():
            logger.warning(
                f"{' '.join(command)}: its output is still held open after it stopped; "
                "leaving the reader to finish on its own"
            )
        else:
            stream.close()
    if timed_out:
        logger.debug(f"{' '.join(command)} printed no line within {timeout}s")
        return LineFailure.TIMED_OUT
    line = lines[0] if lines else ""
    if not line.endswith("\n"):
        logger.debug(f"{' '.join(command)} ended before printing a full line")
        return LineFailure.ENDED
    return line


def _stop(process: subprocess.Popen[str]) -> None:
    # Kill the process if it still runs, and reap it.
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(f"process {process.pid} did not stop after it was killed")


class HcTerminalHost:
    # The hc (herdr-core) implementation of TerminalHost. Reads every terminal, with its labels
    # (herdrmap's links among them), foreground program and title, from the first line of
    # `hc events --json`, then stops it. When that fails it falls back (with a warning, once)
    # to `hc ls --all --json` (without --all hc leaves finished terminals out),
    # `hc ls --label herdrmap.linked=1` and one `hc get` per linked terminal. A snapshot read
    # that timed out, could not start or printed something that is not a snapshot is not tried
    # again by this host, so a page that refreshes does not pay for it each time. Writes only from
    # `herdrmap link`, `unlink` and `start`: `hc label` and `hc run --bg`.
    def __init__(
        self,
        binary: str = _HC_BINARY,
        timeout: float = HOST_LIST_TIMEOUT_SECONDS,
        describe_timeout: float = HOST_DESCRIBE_TIMEOUT_SECONDS,
        snapshot_timeout: float = HOST_SNAPSHOT_TIMEOUT_SECONDS,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._describe_timeout = describe_timeout
        self._snapshot_timeout = snapshot_timeout
        self._link_failure_reported = False
        self._fallback_reported = False
        self._snapshot_disabled = False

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
        snapshot = self._snapshot()
        if snapshot is not None:
            logger.debug(f"hc snapshot read terminals count={len(snapshot)}")
            return snapshot
        listing = self._read(list(_LIST_ARGUMENTS))
        terminals = terminals_from_listing(listing, self._links())
        logger.debug(f"hc listed terminals count={len(terminals)}")
        return terminals

    def _snapshot(self) -> list[Terminal] | None:
        # The snapshot's terminals, or None (a warning the first time) when it cannot be read.
        if self._snapshot_disabled:
            return None
        line = first_line([self._binary, *_SNAPSHOT_ARGUMENTS], self._snapshot_timeout)
        snapshot = snapshot_from_line(line) if isinstance(line, str) else None
        if snapshot is None and line is not LineFailure.ENDED:
            # Slow, missing or not speaking the snapshot: trying again would cost the same.
            self._snapshot_disabled = True
        if snapshot is None:
            message = (
                f"{self._binary} {' '.join(_SNAPSHOT_ARGUMENTS)} gave no snapshot; "
                f"falling back to {self._binary} {' '.join(_LIST_ARGUMENTS)}"
            )
            if self._fallback_reported:
                logger.debug(message)
            else:
                self._fallback_reported = True
                logger.warning(message)
        return snapshot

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

    def set_links(
        self,
        address: str,
        parent: str | None,
        thread: str | None,
        *,
        parent_name: str | None = None,
    ) -> None:
        self._write(["label", address, *link_labels(parent, thread, parent_name=parent_name)])

    def clear_links(self, address: str) -> None:
        self._write(
            [
                "label",
                address,
                f"{_LINK_MARKER_LABEL}=",
                f"{_PARENT_LABEL}=",
                f"{_PARENT_NAME_LABEL}=",
                f"{_THREAD_LABEL}=",
            ]
        )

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
        output = self._write(
            start_arguments(
                name=name,
                parent=parent,
                cwd=cwd,
                argv=argv,
                thread=thread,
                parent_name=parent_name,
                outlive_parent=outlive_parent,
            )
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
        # Only needed for terminals listed without details (the fallback listing).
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
