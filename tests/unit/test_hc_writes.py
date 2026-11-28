from __future__ import annotations

import json
import logging
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from herdrmap_fakes import RecordingHandler

from herdrmap.core.errors import HostWriteError
from herdrmap.data.hc import HcTerminalHost, HostLinks, start_arguments, terminals_from_listing


def _stand_in_hc(folder: Path, *, linked: list[str], labels: dict[str, dict[str, str]]) -> Path:
    # A stand-in hc that records every argv (one line each) and answers ls, get, label and run.
    calls = folder / "calls.txt"
    listing = json.dumps(
        {
            "terminals": [
                {"address": "t7", "cwd": "/home/dev/acme-shop", "state": "live", "agent": "claude"},
                {
                    "address": "t48",
                    "cwd": "/home/dev/acme-shop",
                    "state": "live",
                    "agent": "claude",
                    "parent": "t30",
                },
                {"address": "t30", "cwd": "/home/dev/docs", "state": "live", "agent": "claude"},
            ]
        }
    )
    linked_listing = json.dumps({"terminals": [{"address": address} for address in linked]})
    get_cases = "".join(
        f"    {address}) echo '{json.dumps({'address': address, 'labels': address_labels})}' ;;\n"
        for address, address_labels in labels.items()
    )
    script = folder / "hc"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {calls}\n'
        'case "$1" in\n'
        "  ls)\n"
        f"    if [ \"$4\" = \"--label\" ]; then echo '{linked_listing}'; else echo '{listing}'; fi ;;\n"
        '  get) case "$2" in\n'
        f"{get_cases}"
        "    *) exit 1 ;; esac ;;\n"
        "  label) [ \"$2\" = t404 ] && { echo 'not_found' >&2; exit 1; }; echo '{}' ;;\n"
        '  run) echo \'{"address": "t9z", "name": "stream-docs"}\' ;;\n'
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _calls(folder: Path) -> list[str]:
    return (folder / "calls.txt").read_text().splitlines()


def test_links_are_read_from_marked_terminals_only_and_the_label_wins(tmp_path: Path) -> None:
    stand_in = _stand_in_hc(
        tmp_path,
        linked=["t48"],
        labels={
            "t48": {
                "herdrmap.linked": "1",
                "herdrmap.parent": "t7",
                "herdrmap.inbox-thread": "msg_01A",
            }
        },
    )

    terminals = {
        terminal.address: terminal
        for terminal in HcTerminalHost(binary=str(stand_in)).list_terminals()
    }

    assert (terminals["t48"].linked_parent, terminals["t48"].parent) == ("t7", "t30")
    assert terminals["t48"].inbox_thread == "msg_01A"
    # The stand-in prints no snapshot, so the links come through the fallback listing.
    assert _calls(tmp_path) == [
        "events --json",
        "ls --all --json",
        "ls --all --json --label herdrmap.linked=1",
        "get t48 --json",
    ]


def test_with_a_snapshot_links_come_from_labels_without_the_marker_or_hc_get(
    tmp_path: Path,
) -> None:
    # A link written before the marker existed (or with it removed) is still read.
    calls = tmp_path / "calls.txt"
    snapshot = json.dumps(
        {
            "seq": 1,
            "terminals": [
                {
                    "address": "t7",
                    "argv": ["claude"],
                    "cwd": "/home/dev/acme-shop",
                    "state": "live",
                    "labels": {},
                },
                {
                    "address": "t48",
                    "argv": ["claude"],
                    "cwd": "/home/dev/acme-shop",
                    "state": "live",
                    "parent": "t30",
                    "labels": {"herdrmap.parent": "t7", "herdrmap.inbox-thread": "msg_01A"},
                },
            ],
        }
    )
    script = tmp_path / "hc"
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {calls}\n'
        '[ "$1" = "events" ] || exit 1\n'
        f"cat <<'SNAPSHOT'\n{snapshot}\nSNAPSHOT\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    terminals = {
        terminal.address: terminal
        for terminal in HcTerminalHost(binary=str(script)).list_terminals()
    }

    assert (terminals["t48"].linked_parent, terminals["t48"].parent) == ("t7", "t30")
    assert terminals["t48"].inbox_thread == "msg_01A"
    assert calls.read_text().splitlines() == ["events --json"]


@pytest.mark.parametrize(
    "child, link, expected_linked_parent",
    [
        ("t48", HostLinks(parent="t7"), "t7"),
        ("build-box/t3", HostLinks(parent="t5"), "t5"),
        ("build-box/t3", HostLinks(parent="build-box/t5"), "build-box/t5"),
        ("t48", HostLinks(), None),
    ],
    ids=["local", "bare-value-is-local-even-on-a-remote-child", "remote-value", "no-link"],
)
def test_a_link_label_is_reported_exactly_as_stored_beside_hcs_parent(
    child: str, link: HostLinks, expected_linked_parent: str | None
) -> None:
    entries: list[dict[str, str | None]] = [
        {"address": address, "cwd": "/home/dev/acme-shop", "state": "live"}
        for address in ["t7", "t30", "t5", "build-box/t5"]
    ]
    entries.append(
        {"address": child, "cwd": "/home/dev/acme-shop", "state": "live", "parent": "t30"}
    )

    terminals = terminals_from_listing(json.dumps({"terminals": entries}), {child: link})

    terminal = next(terminal for terminal in terminals if terminal.address == child)
    assert terminal.linked_parent == expected_linked_parent
    assert terminal.parent == "t30"


def test_a_link_read_failure_is_reported_once(tmp_path: Path) -> None:
    script = tmp_path / "hc"
    script.write_text(
        "#!/bin/sh\n"
        '[ "$4" = "--label" ] && { echo "label filter down" >&2; exit 1; }\n'
        "echo '{\"terminals\": []}'\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    handler = RecordingHandler()
    hc_logger = logging.getLogger("herdrmap.data.hc")
    hc_logger.addHandler(handler)
    host = HcTerminalHost(binary=str(script))
    try:
        host.list_terminals()
        host.list_terminals()
    finally:
        hc_logger.removeHandler(handler)

    link_warnings = [
        record
        for record in handler.records
        if record.levelno == logging.WARNING and "links could not be read" in record.getMessage()
    ]
    assert len(link_warnings) == 1


@pytest.mark.parametrize(
    "action, expected_call",
    [
        (
            lambda host: host.set_links("t48", "t7", "msg_01A"),
            "label t48 herdrmap.linked=1 herdrmap.parent=t7 herdrmap.inbox-thread=msg_01A",
        ),
        (
            lambda host: host.set_links("t48", "t7", None),
            "label t48 herdrmap.linked=1 herdrmap.parent=t7",
        ),
        (
            lambda host: host.clear_links("t48"),
            "label t48 herdrmap.linked= herdrmap.parent= herdrmap.inbox-thread=",
        ),
    ],
    ids=["link-with-thread", "link", "unlink"],
)
def test_link_writes_are_hc_label_calls(
    tmp_path: Path, action: Callable[[HcTerminalHost], None], expected_call: str
) -> None:
    stand_in = _stand_in_hc(tmp_path, linked=[], labels={})

    action(HcTerminalHost(binary=str(stand_in)))

    assert _calls(tmp_path) == [expected_call]


def test_start_runs_hc_in_the_background_with_parent_and_labels(tmp_path: Path) -> None:
    stand_in = _stand_in_hc(tmp_path, linked=[], labels={})

    address = HcTerminalHost(binary=str(stand_in)).start(
        "stream-docs", "t7", Path("/home/dev/docs"), ["claude", "--model", "opus"], "msg_01A"
    )

    assert address == "t9z"
    assert _calls(tmp_path) == [
        "run --bg --json --name stream-docs --cwd /home/dev/docs --parent t7 "
        "--label herdrmap.linked=1 --label herdrmap.parent=t7 --label herdrmap.inbox-thread=msg_01A "
        "-- claude --model opus"
    ]


@pytest.mark.parametrize(
    "parent, thread, expected_tail",
    [
        (
            "t7",
            None,
            [
                "--parent",
                "t7",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=t7",
                "--",
                "bash",
            ],
        ),
        (
            "build-box/t7",
            None,
            [
                "--parent",
                "build-box/t7",
                "--on",
                "build-box",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=build-box/t7",
                "--",
                "bash",
            ],
        ),
    ],
    ids=["local-parent", "remote-parent-runs-on-its-machine"],
)
def test_start_arguments(parent: str, thread: str | None, expected_tail: list[str]) -> None:
    arguments = start_arguments(
        name="stream-docs", parent=parent, cwd=Path("/home/dev/docs"), argv=["bash"], thread=thread
    )

    assert arguments[:7] == [
        "run",
        "--bg",
        "--json",
        "--name",
        "stream-docs",
        "--cwd",
        "/home/dev/docs",
    ]
    assert arguments[7:] == expected_tail
    assert "--outlive-parent" not in arguments


def test_a_refused_label_is_a_host_write_error(tmp_path: Path) -> None:
    stand_in = _stand_in_hc(tmp_path, linked=[], labels={})

    with pytest.raises(HostWriteError, match="not_found"):
        HcTerminalHost(binary=str(stand_in)).set_links("t404", "t7", None)
