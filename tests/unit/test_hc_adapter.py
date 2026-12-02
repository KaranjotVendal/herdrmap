from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import stat
import time
from pathlib import Path

import pytest
from herdrmap_fakes import RecordingHandler

from herdrmap.core.errors import HostError
from herdrmap.core.models import AgentStatus, Place, TerminalDetails, TerminalState
from herdrmap.data.hc import (
    HcTerminalHost,
    LineFailure,
    attach_target,
    details_from_entry,
    first_line,
    model_from_argv,
    place_from_where,
    snapshot_from_line,
    terminals_from_listing,
    title_from,
    view_of,
)


def _listing(*entries: dict[str, object]) -> str:
    return json.dumps({"terminals": list(entries), "machines": []})


def _entry(address: str, **fields: object) -> dict[str, object]:
    return {"address": address, "cwd": "/home/dev/acme-shop", "state": "live", **fields}


@pytest.mark.parametrize(
    "where, expected",
    [
        ("acme-shop / 7", Place(space="acme-shop", tab="7")),
        ("acme-shop", Place(space="acme-shop", tab=None)),
        (" / 1", Place(space=None, tab="1")),
        ("acme-shop / ", Place(space="acme-shop", tab=None)),
        ("acme / shop / 2", Place(space="acme", tab="shop / 2")),
        (" / ", None),
        (None, None),
    ],
    ids=[
        "space-and-tab",
        "space-only",
        "tab-only",
        "empty-tab",
        "separator-in-tab",
        "blank",
        "none",
    ],
)
def test_where_becomes_a_place(where: str | None, expected: Place | None) -> None:
    assert place_from_where(where) == expected


def test_an_entry_maps_to_a_host_neutral_terminal() -> None:
    [terminal] = terminals_from_listing(
        _listing(
            _entry(
                "build-box/t13",
                name="stream-checkout",
                where="acme-shop / 7",
                agent="claude-code",
                status="working",
                turn=4,
            )
        )
    )

    assert terminal.model_dump() == {
        "address": "build-box/t13",
        "name": "stream-checkout",
        "place": {"space": "acme-shop", "tab": "7"},
        "cwd": Path("/home/dev/acme-shop"),
        "machine": "build-box",
        "agent": "claude-code",
        "status": AgentStatus.WORKING,
        "state": TerminalState.LIVE,
        "parent": None,
        "linked_parent": None,
        "linked_parent_name": None,
        "linked_parent_candidates": [],
        "inbox_thread": None,
        "labels": {},
        "foreground_argv": [],
        "view_of": None,
        "details": None,
        "marked_orchestrator": False,
    }


@pytest.mark.parametrize(
    "raw_status, expected",
    [
        ("idle", AgentStatus.IDLE),
        (None, AgentStatus.NONE),
        ("", AgentStatus.NONE),
        ("napping", AgentStatus.UNKNOWN),
    ],
    ids=["known", "missing", "empty", "unlisted"],
)
def test_the_status_is_read_without_failing_on_new_values(
    raw_status: str | None, expected: AgentStatus
) -> None:
    [terminal] = terminals_from_listing(_listing(_entry("t1", status=raw_status)))

    assert terminal.status is expected


@pytest.mark.parametrize(
    "other_addresses, expected_parent",
    [
        (["t5", "build-box/t5"], "build-box/t5"),
        (["t5"], "t5"),
    ],
    ids=["same-machine-parent-exists", "falls-back-to-local"],
)
def test_a_remote_terminal_with_a_bare_parent_prefers_its_own_machine(
    other_addresses: list[str], expected_parent: str
) -> None:
    entries = [_entry(address) for address in other_addresses]
    listing = _listing(*entries, _entry("build-box/t13", parent="t5"))

    terminals = {terminal.address: terminal for terminal in terminals_from_listing(listing)}

    assert terminals["build-box/t13"].parent == expected_parent


def test_terminals_come_back_in_natural_address_order() -> None:
    listing = _listing(*(_entry(address) for address in ["build-box/t2", "t10", "ta", "t9", "t1"]))

    addresses = [terminal.address for terminal in terminals_from_listing(listing)]

    assert addresses == ["t1", "t9", "ta", "t10", "build-box/t2"]


def test_an_entry_without_an_address_or_folder_is_skipped() -> None:
    listing = _listing({"cwd": "/home/dev/acme-shop"}, {"address": "t2"}, _entry("t3"))

    assert [terminal.address for terminal in terminals_from_listing(listing)] == ["t3"]


@pytest.mark.parametrize(
    "listing",
    ["not json", json.dumps({"machines": []}), json.dumps([1, 2])],
    ids=["invalid-json", "no-terminals-key", "not-an-object"],
)
def test_unreadable_output_is_a_host_error(listing: str) -> None:
    with pytest.raises(HostError):
        terminals_from_listing(listing)


@pytest.mark.parametrize(
    "binary", ["herdrmap-test-missing-binary", "false"], ids=["missing", "fails"]
)
def test_a_host_program_that_cannot_list_is_a_host_error(binary: str) -> None:
    with pytest.raises(HostError):
        HcTerminalHost(binary=binary).list_terminals()


def test_the_host_is_asked_for_finished_terminals_too(tmp_path: Path) -> None:
    # A stand-in hc that answers only `ls --all --json`, with one live and one finished
    # terminal.
    listing = _listing(_entry("t1"), _entry("t2", state="finished"))
    stand_in = tmp_path / "hc"
    stand_in.write_text(
        '#!/bin/sh\n[ "$*" = "ls --all --json" ] || exit 9\n'
        f"cat <<'LISTING'\n{listing}\nLISTING\n"
    )
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)

    terminals = HcTerminalHost(binary=str(stand_in)).list_terminals()

    assert [(terminal.address, terminal.state) for terminal in terminals] == [
        ("t1", TerminalState.LIVE),
        ("t2", TerminalState.FINISHED),
    ]


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["claude", "--model", "opus"], "opus"),
        (["claude", "--model=sonnet", "--resume"], "sonnet"),
        (["claude", "--resume"], None),
        (["claude", "--model"], None),
        (["claude", "--model="], None),
        ("claude --model opus", None),
        (None, None),
    ],
    ids=[
        "separate-value",
        "equals-value",
        "no-model",
        "dangling-option",
        "empty-value",
        "not-a-list",
        "none",
    ],
)
def test_the_model_comes_from_the_command_line(argv: object, expected: str | None) -> None:
    assert model_from_argv(argv) == expected


@pytest.mark.parametrize(
    "raw_title, expected",
    [
        ("Checkout work", "Checkout work"),
        ("\u2733 Checkout work", "Checkout work"),
        ("\u2810 Checkout work", "Checkout work"),
        ("(draft) checkout", "(draft) checkout"),
        ("\u2733 ", None),
        ("", None),
        (None, None),
    ],
    ids=["plain", "status-mark", "spinner", "leading-bracket-kept", "only-a-mark", "empty", "none"],
)
def test_the_title_loses_leading_status_symbols(raw_title: object, expected: str | None) -> None:
    assert title_from(raw_title) == expected


@pytest.mark.parametrize(
    "document, expected",
    [
        (
            {"title": "Checkout work", "argv": ["claude", "--model", "opus"]},
            TerminalDetails(title="Checkout work", model="opus"),
        ),
        (
            {
                "title": "Checkout work",
                "argv": ["claude"],
                "foreground": {"argv": ["claude", "--model=haiku"]},
            },
            TerminalDetails(title="Checkout work", model="haiku"),
        ),
        ({"argv": ["zsh"]}, TerminalDetails()),
        (["not", "an", "object"], TerminalDetails()),
    ],
    ids=["launched-model", "foreground-model", "nothing", "not-an-object"],
)
def test_details_from_entry(document: object, expected: TerminalDetails) -> None:
    assert details_from_entry(document) == expected


def test_terminals_are_described_one_get_each_and_failures_left_out(tmp_path: Path) -> None:
    stand_in = tmp_path / "hc"
    stand_in.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "get" ] && [ "$3" = "--json" ] || exit 9\n'
        'case "$2" in\n'
        '  t1) echo \'{"title": "Lead the shop", "argv": ["claude", "--model", "opus"]}\' ;;\n'
        "  t2) echo 'not json' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)

    details = HcTerminalHost(binary=str(stand_in)).describe_terminals(["t1", "t2", "t3"])

    assert details == {"t1": TerminalDetails(title="Lead the shop", model="opus")}


def _snapshot_entry(address: str, **fields: object) -> dict[str, object]:
    # One terminal as the first line of `hc events --json` carries it (hc's Terminal schema).
    return {
        "address": address,
        "argv": ["zsh", "-l"],
        "cwd": "/home/dev/acme-shop",
        "state": "live",
        "labels": {"where": "acme-shop / 1"},
        "name": None,
        "parent": None,
        "status": None,
        "title": "",
        "foreground": {
            "argv": ["zsh", "-l"],
            "cwd": "/home/dev/acme-shop",
            "name": "zsh",
            "pid": 1,
        },
        **fields,
    }


def _snapshot_line(*entries: dict[str, object]) -> str:
    return json.dumps({"channel": None, "seq": 42, "terminals": list(entries)}) + "\n"


def test_a_snapshot_entry_carries_labels_links_foreground_and_details() -> None:
    snapshot = snapshot_from_line(
        _snapshot_line(
            _snapshot_entry(
                "build-box/t13",
                name="stream-checkout",
                argv=["claude", "--model", "opus"],
                parent="t5",
                status={"app": "claude-code", "state": "working"},
                title="\u2733 Checkout work",
                labels={
                    "where": "acme-shop / 7",
                    "herdrmap.linked": "1",
                    "herdrmap.parent": "t7",
                    "herdrmap.inbox-thread": "msg_01A",
                },
                foreground={
                    "argv": ["claude", "--model", "opus"],
                    "cwd": "/home/dev/acme-shop",
                    "name": "2.1.0",
                    "pid": 7,
                },
            ),
            _snapshot_entry("build-box/t5"),
        )
    )

    assert snapshot is not None
    terminal = next(terminal for terminal in snapshot if terminal.address.endswith("13"))
    assert terminal.model_dump() == {
        "address": "build-box/t13",
        "name": "stream-checkout",
        "place": {"space": "acme-shop", "tab": "7"},
        "cwd": Path("/home/dev/acme-shop"),
        "machine": "build-box",
        "agent": "claude-code",
        "status": AgentStatus.WORKING,
        "state": TerminalState.LIVE,
        "parent": "build-box/t5",
        "linked_parent": "t7",
        "linked_parent_name": None,
        "linked_parent_candidates": [],
        "inbox_thread": "msg_01A",
        "labels": {
            "where": "acme-shop / 7",
            "herdrmap.linked": "1",
            "herdrmap.parent": "t7",
            "herdrmap.inbox-thread": "msg_01A",
        },
        "foreground_argv": ["claude", "--model", "opus"],
        "view_of": None,
        "details": {"title": "Checkout work", "model": "opus"},
        "marked_orchestrator": False,
    }


@pytest.mark.parametrize(
    "labels, expected",
    [
        ({"pan.role": "orchestrator"}, True),
        ({"pan.role": "stream"}, False),
        ({"pan.role": ""}, False),
        ({}, False),
    ],
    ids=["orchestrator", "other-role", "empty-role", "no-role"],
)
def test_a_snapshot_entry_is_marked_an_orchestrator_by_its_role_label(
    labels: dict[str, str], expected: bool
) -> None:
    snapshot = snapshot_from_line(_snapshot_line(_snapshot_entry("t1", labels=labels)))

    assert snapshot is not None
    [terminal] = snapshot
    assert terminal.marked_orchestrator is expected


@pytest.mark.parametrize(
    "fields, expected_agent, expected_status",
    [
        ({"status": {"app": "pi", "state": "done"}}, "pi", AgentStatus.DONE),
        ({"status": None, "argv": ["/bin/zsh", "-l"]}, "zsh", AgentStatus.NONE),
        ({"status": {"state": "blocked"}, "argv": ["claude"]}, "claude", AgentStatus.BLOCKED),
        ({"status": {"app": "pi", "state": "napping"}}, "pi", AgentStatus.UNKNOWN),
        ({"status": None, "argv": []}, None, AgentStatus.NONE),
    ],
    ids=["status-app", "program-basename", "status-without-app", "unlisted-state", "no-argv"],
)
def test_a_snapshot_entry_names_its_agent_as_hc_ls_does(
    fields: dict[str, object], expected_agent: str | None, expected_status: AgentStatus
) -> None:
    snapshot = snapshot_from_line(_snapshot_line(_snapshot_entry("t1", **fields)))

    assert snapshot is not None
    [terminal] = snapshot
    assert (terminal.agent, terminal.status) == (expected_agent, expected_status)


@pytest.mark.parametrize(
    "line",
    [
        "not json\n",
        json.dumps({"terminals": []}) + "\n",
        json.dumps({"seq": True, "terminals": []}) + "\n",
        json.dumps({"seq": 1, "terminals": {}}) + "\n",
        json.dumps({"jsonrpc": "2.0", "method": "event", "params": {}}) + "\n",
        json.dumps([1, 2]) + "\n",
    ],
    ids=["invalid-json", "no-seq", "boolean-seq", "terminals-not-a-list", "an-event", "a-list"],
)
def test_a_line_that_is_not_a_snapshot_is_none(line: str) -> None:
    assert snapshot_from_line(line) is None


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["hc", "attach", "stream-checkout"], "stream-checkout"),
        (["/usr/local/bin/hc", "attach", "build-box/t13"], "build-box/t13"),
        (["hc", "attach", "--observe", "--history", "50", "t48"], "t48"),
        (["hc", "attach"], None),
        (["hc", "ls", "--json"], None),
        (["claude", "attach", "t48"], None),
        ([], None),
    ],
    ids=[
        "by-name",
        "full-path-remote",
        "with-options",
        "no-target",
        "other-command",
        "not-hc",
        "empty",
    ],
)
def test_attach_target(argv: list[str], expected: str | None) -> None:
    assert attach_target(argv) == expected


@pytest.mark.parametrize(
    "labels, foreground_argv, expected",
    [
        ({"view-of": "stream-checkout"}, ["zsh"], "stream-checkout"),
        ({}, ["hc", "attach", "stream-checkout"], "stream-checkout"),
        ({"view-of": "stream-checkout"}, ["hc", "attach", "t48"], "stream-checkout"),
        ({"view-of": ""}, ["zsh"], None),
        ({}, ["claude", "--resume"], None),
    ],
    ids=["label", "attach", "label-wins", "empty-label", "not-a-view"],
)
def test_a_view_tab_is_found_by_its_label_or_its_attach(
    labels: dict[str, str], foreground_argv: list[str], expected: str | None
) -> None:
    assert view_of(labels, foreground_argv) == expected


def _script(folder: Path, body: str) -> Path:
    script = folder / "hc"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_the_snapshot_is_one_line_read_and_then_the_command_is_stopped(tmp_path: Path) -> None:
    # A stand-in hc whose `events --json` prints a snapshot line and then hangs, as the real
    # one does while it waits for events. It records every call and its own process id.
    calls = tmp_path / "calls.txt"
    pid_file = tmp_path / "events.pid"
    line = _snapshot_line(_snapshot_entry("t1"), _snapshot_entry("t2", state="finished"))
    stand_in = _script(
        tmp_path,
        f'printf "%s\\n" "$*" >> {calls}\n'
        '[ "$*" = "events --json" ] || exit 9\n'
        f"echo $$ > {pid_file}\n"
        f"cat <<'SNAPSHOT'\n{line}SNAPSHOT\n"
        "exec sleep 30",
    )

    started = time.monotonic()
    terminals = HcTerminalHost(binary=str(stand_in)).list_terminals()

    assert time.monotonic() - started < 10
    assert [(terminal.address, terminal.state) for terminal in terminals] == [
        ("t1", TerminalState.LIVE),
        ("t2", TerminalState.FINISHED),
    ]
    assert calls.read_text().splitlines() == ["events --json"]
    assert not _is_running(int(pid_file.read_text()))


@pytest.mark.parametrize(
    "events_body",
    ["echo 'events are down' >&2; exit 1", "echo $$ > {pid_file}; exec sleep 30", "echo '{{}}'"],
    ids=["fails", "hangs-without-a-line", "not-a-snapshot"],
)
def test_without_a_snapshot_the_listing_is_read_with_one_warning(
    tmp_path: Path, events_body: str
) -> None:
    pid_file = tmp_path / "events.pid"
    listing = _listing(_entry("t1"), _entry("t2", state="finished"))
    stand_in = _script(
        tmp_path,
        'if [ "$1" = "events" ]; then\n'
        f"  {events_body.format(pid_file=pid_file)}\n"
        "fi\n"
        '[ "$*" = "ls --all --json" ] || { echo \'{"terminals": []}\'; exit 0; }\n'
        f"cat <<'LISTING'\n{listing}\nLISTING",
    )
    handler = RecordingHandler()
    hc_logger = logging.getLogger("herdrmap.data.hc")
    hc_logger.addHandler(handler)
    host = HcTerminalHost(binary=str(stand_in), snapshot_timeout=0.5)
    try:
        first = host.list_terminals()
        second = host.list_terminals()
    finally:
        hc_logger.removeHandler(handler)

    assert [terminal.address for terminal in first] == ["t1", "t2"]
    assert second == first
    warnings = [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ]
    assert [message for message in warnings if "falling back" in message] == [
        f"{stand_in} events --json gave no snapshot; falling back to {stand_in} ls --all --json"
    ]
    if pid_file.exists():
        assert not _is_running(int(pid_file.read_text()))


def _hc_with_events(folder: Path, events_body: str) -> tuple[Path, Path]:
    # A stand-in hc that records every call; `events` runs `events_body`, `ls` lists one
    # terminal (and no linked ones).
    calls = folder / "calls.txt"
    listing = _listing(_entry("t1"))
    stand_in = _script(
        folder,
        f'printf "%s\\n" "$*" >> {calls}\n'
        'if [ "$1" = "events" ]; then\n'
        f"  {events_body}\n"
        "fi\n"
        '[ "$*" = "ls --all --json" ] || { echo \'{"terminals": []}\'; exit 0; }\n'
        f"cat <<'LISTING'\n{listing}\nLISTING",
    )
    return stand_in, calls


def test_a_helper_holding_the_output_open_does_not_hang_the_read(tmp_path: Path) -> None:
    # `events` forks a helper that inherits stdout and keeps it open after hc itself is
    # killed, and prints nothing: herdrmap must give up on the reader and fall back.
    helper_pid = tmp_path / "helper.pid"
    stand_in, _calls = _hc_with_events(
        tmp_path, f"sleep 30 & echo $! > {helper_pid}; exec sleep 30"
    )
    handler = RecordingHandler()
    hc_logger = logging.getLogger("herdrmap.data.hc")
    hc_logger.addHandler(handler)
    try:
        started = time.monotonic()
        terminals = HcTerminalHost(binary=str(stand_in), snapshot_timeout=0.5).list_terminals()
        elapsed = time.monotonic() - started
    finally:
        hc_logger.removeHandler(handler)
        if helper_pid.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(helper_pid.read_text()), signal.SIGKILL)

    assert [terminal.address for terminal in terminals] == ["t1"]
    assert elapsed < 15
    assert any("still held open" in record.getMessage() for record in handler.records)


@pytest.mark.parametrize(
    "events_body, expected_events_calls",
    [
        ("exec sleep 30", 1),
        ("echo 'not a snapshot'; exit 0", 1),
        ("echo 'events are down' >&2; exit 1", 2),
    ],
    ids=["timed-out-is-not-retried", "unusable-is-not-retried", "a-quick-failure-is-retried"],
)
def test_a_slow_or_unusable_snapshot_is_not_tried_again_by_the_same_host(
    tmp_path: Path, events_body: str, expected_events_calls: int
) -> None:
    stand_in, calls = _hc_with_events(tmp_path, events_body)
    host = HcTerminalHost(binary=str(stand_in), snapshot_timeout=0.5)

    host.list_terminals()
    host.list_terminals()

    # Counted, not timed: a snapshot read that is not tried again never runs `hc events`, so
    # the count alone shows the second listing did not wait on it (a wall-clock bound failed
    # on a loaded machine). Each listing still falls back to `hc ls` (or reads the snapshot).
    lines = calls.read_text().splitlines()
    assert lines.count("events --json") == expected_events_calls
    assert lines.count("ls --all --json") == 2


def test_a_missing_program_is_not_tried_again(tmp_path: Path) -> None:
    host = HcTerminalHost(binary=str(tmp_path / "no-such-hc"))

    for _attempt in range(2):
        with pytest.raises(HostError):
            host.list_terminals()

    assert first_line([str(tmp_path / "no-such-hc")], 1.0) is LineFailure.START


def test_snapshot_terminals_carry_their_page_details(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    line = _snapshot_line(
        _snapshot_entry("t1", title="Lead the shop", argv=["claude", "--model", "opus"])
    )
    stand_in = _script(
        tmp_path,
        f'printf "%s\\n" "$*" >> {calls}\n'
        '[ "$1" = "events" ] || exit 1\n'
        f"cat <<'SNAPSHOT'\n{line}SNAPSHOT",
    )

    [terminal] = HcTerminalHost(binary=str(stand_in)).list_terminals()

    assert terminal.details == TerminalDetails(title="Lead the shop", model="opus")
    assert calls.read_text().splitlines() == ["events --json"]
