from __future__ import annotations

import json
import logging
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from herdrmap_fakes import (
    FakeAttentionSource,
    FakeBranchReader,
    RecordingHandler,
    make_terminal,
)
from typer.testing import CliRunner

from herdrmap.backend.project_map import map_projects
from herdrmap.core.errors import HostWriteError
from herdrmap.core.models import SessionRole
from herdrmap.data.hc import HcTerminalHost, HostLinks, start_arguments, terminals_from_listing
from herdrmap.frontend.app import create_app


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
            "label t48 herdrmap.linked=1 herdrmap.parent=t7 herdrmap.parent-name= "
            "herdrmap.inbox-thread=msg_01A",
        ),
        (
            lambda host: host.set_links("t48", "t7", None),
            "label t48 herdrmap.linked=1 herdrmap.parent=t7 herdrmap.parent-name=",
        ),
        (
            lambda host: host.set_links("t48", "t7", None, parent_name="acme-lead"),
            "label t48 herdrmap.linked=1 herdrmap.parent=t7 herdrmap.parent-name=acme-lead",
        ),
        (
            lambda host: host.set_links("t48", "build-box/t7", None, parent_name="box-lead"),
            "label t48 herdrmap.linked=1 herdrmap.parent=build-box/t7 "
            "herdrmap.parent-name=build-box/box-lead",
        ),
        (
            lambda host: host.set_links("t48", None, "msg_01A"),
            "label t48 herdrmap.linked=1 herdrmap.inbox-thread=msg_01A",
        ),
        (
            lambda host: host.clear_links("t48"),
            "label t48 herdrmap.linked= herdrmap.parent= herdrmap.parent-name= "
            "herdrmap.inbox-thread=",
        ),
    ],
    ids=[
        "link-with-thread-removes-an-old-name",
        "link-removes-an-old-name",
        "link-by-name",
        "remote-link-by-name",
        "thread-only-keeps-the-parent-labels",
        "unlink",
    ],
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
        "run --bg --json --name stream-docs --cwd /home/dev/docs --parent t7 --outlive-parent "
        "--label herdrmap.linked=1 --label herdrmap.parent=t7 --label herdrmap.inbox-thread=msg_01A "
        "-- claude --model opus"
    ]


@pytest.mark.parametrize(
    "parent, parent_name, outlive_parent, expected_tail",
    [
        (
            "t7",
            None,
            True,
            [
                "--parent",
                "t7",
                "--outlive-parent",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=t7",
            ],
        ),
        (
            "t7",
            None,
            False,
            ["--parent", "t7", "--label", "herdrmap.linked=1", "--label", "herdrmap.parent=t7"],
        ),
        (
            "t7",
            "acme-lead",
            True,
            [
                "--parent",
                "t7",
                "--outlive-parent",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=t7",
                "--label",
                "herdrmap.parent-name=acme-lead",
            ],
        ),
        (
            "build-box/t7",
            None,
            True,
            [
                "--parent",
                "build-box/t7",
                "--outlive-parent",
                "--on",
                "build-box",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=build-box/t7",
            ],
        ),
        (
            "build-box/t7",
            "box-lead",
            False,
            [
                "--parent",
                "build-box/t7",
                "--on",
                "build-box",
                "--label",
                "herdrmap.linked=1",
                "--label",
                "herdrmap.parent=build-box/t7",
                "--label",
                "herdrmap.parent-name=build-box/box-lead",
            ],
        ),
    ],
    ids=[
        "outlives-by-default",
        "ends-with-its-parent",
        "local-parent-by-name",
        "remote-parent-runs-on-its-machine",
        "remote-parent-by-name-keeps-its-machine",
    ],
)
def test_start_arguments(
    parent: str, parent_name: str | None, outlive_parent: bool, expected_tail: list[str]
) -> None:
    arguments = start_arguments(
        name="stream-docs",
        parent=parent,
        cwd=Path("/home/dev/docs"),
        argv=["bash"],
        thread=None,
        parent_name=parent_name,
        outlive_parent=outlive_parent,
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
    assert arguments[7:] == [*expected_tail, "--", "bash"]


def test_a_refused_label_is_a_host_write_error(tmp_path: Path) -> None:
    stand_in = _stand_in_hc(tmp_path, linked=[], labels={})

    with pytest.raises(HostWriteError, match="not_found"):
        HcTerminalHost(binary=str(stand_in)).set_links("t404", "t7", None)


def _named(
    address: str, name: str, *, state: str = "live", parent: str | None = None
) -> dict[str, str | None]:
    return {
        "address": address,
        "name": name,
        "cwd": "/home/dev/acme-shop",
        "state": state,
        "agent": "claude",
        "parent": parent,
    }


@pytest.mark.parametrize(
    "child, parent_name, expected_candidates",
    [
        ("t48", "acme-lead", ["t60"]),
        ("t48", "build-box/box-lead", ["build-box/t5"]),
        ("build-box/t3", "box-lead", ["t61"]),
        ("t48", "build-box/acme-lead", []),
        ("t48", "stream-gone", []),
        ("t48", "twin", ["t62", "t63"]),
        ("t48", "stream-checkout", []),
        ("t48", "t9z", ["t66"]),
        ("t48", None, []),
    ],
    ids=[
        "restarted-orchestrator-by-its-live-name",
        "remote-name-on-its-machine",
        "bare-name-is-local-even-on-a-remote-child",
        "remote-name-never-matches-a-local-one",
        "no-live-terminal-has-it",
        "several-live-terminals-share-it",
        "never-the-terminal-carrying-it",
        "an-address-shaped-name-is-a-name",
        "no-name-recorded",
    ],
)
def test_a_parent_name_label_lists_the_other_live_terminals_with_that_name(
    child: str, parent_name: str | None, expected_candidates: list[str]
) -> None:
    entries = [
        _named("t7", "acme-lead", state="finished"),
        _named("t60", "acme-lead"),
        _named("t61", "box-lead"),
        _named("build-box/t5", "box-lead"),
        _named("t62", "twin"),
        _named("t63", "twin"),
        _named("t64", "stream-gone", state="finished"),
        _named("t66", "t9z"),
        _named(child, "stream-checkout", parent="t30"),
    ]

    terminals = terminals_from_listing(
        json.dumps({"terminals": entries}),
        {child: HostLinks(parent="t7", parent_name=parent_name)},
    )

    terminal = next(terminal for terminal in terminals if terminal.address == child)
    assert terminal.linked_parent_candidates == expected_candidates
    assert (terminal.linked_parent, terminal.linked_parent_name) == ("t7", parent_name)


def _snapshot_hc(folder: Path, raw_terminals: list[dict[str, object]]) -> Path:
    # A stand-in hc that records every argv, prints one snapshot for `events` and accepts
    # `label`.
    calls = folder / "calls.txt"
    snapshot = json.dumps({"seq": 1, "terminals": raw_terminals})
    script = folder / "hc"
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {calls}\n'
        'case "$1" in\n'
        f"  events) cat <<'SNAPSHOT'\n{snapshot}\nSNAPSHOT\n  ;;\n"
        "  label) echo '{}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _snapshot_terminal(
    address: str,
    name: str | None,
    *,
    state: str = "live",
    parent: str | None = None,
    labels: dict[str, str] | None = None,
    argv: list[str] | None = None,
) -> dict[str, object]:
    return {
        "address": address,
        "name": name,
        "argv": argv or ["claude"],
        "cwd": "/home/dev/acme-shop",
        "state": state,
        "parent": parent,
        "labels": labels or {},
    }


_FINISHED_LEAD = _snapshot_terminal("t7", "acme-lead", state="finished")


@pytest.mark.parametrize(
    "orchestrators, stream_name, links, expected_parent",
    [
        (
            [_FINISHED_LEAD, _snapshot_terminal("t60", "acme-lead")],
            "stream-checkout",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            "t60",
        ),
        (
            [_FINISHED_LEAD],
            "stream-checkout",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            "t30",
        ),
        (
            [
                _FINISHED_LEAD,
                _snapshot_terminal("t60", "acme-lead"),
                _snapshot_terminal("t61", "acme-lead"),
            ],
            "stream-checkout",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            "t30",
        ),
        (
            [
                _snapshot_terminal("t7", "acme-lead", argv=["zsh"]),
                _snapshot_terminal("t60", "acme-lead"),
            ],
            "stream-checkout",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            "t60",
        ),
        (
            [_FINISHED_LEAD, _snapshot_terminal("t60", "docs-two")],
            "stream-checkout",
            {"herdrmap.parent": "t60", "herdrmap.parent-name": "acme-lead"},
            "t60",
        ),
        (
            [_FINISHED_LEAD, _snapshot_terminal("t70", "t9z")],
            "stream-checkout",
            {"herdrmap.parent": "t9z"},
            "t30",
        ),
        (
            [_FINISHED_LEAD, _snapshot_terminal("t70", "t9z")],
            "stream-checkout",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "t9z"},
            "t70",
        ),
        (
            [_FINISHED_LEAD],
            "acme-lead",
            {"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            "t30",
        ),
        (
            [
                _snapshot_terminal("build-box/t7", "box-lead", state="finished"),
                _snapshot_terminal("build-box/t9", "box-lead"),
            ],
            "stream-checkout",
            {"herdrmap.parent": "build-box/t7", "herdrmap.parent-name": "build-box/box-lead"},
            "build-box/t9",
        ),
        (
            [_snapshot_terminal("t65", "box-lead")],
            "stream-checkout",
            {"herdrmap.parent": "build-box/t7", "herdrmap.parent-name": "build-box/box-lead"},
            "t30",
        ),
    ],
    ids=[
        "restarted-orchestrator-is-the-parent-again",
        "no-live-match-falls-back-to-hcs-parent",
        "two-live-agents-share-the-name-so-it-falls-back",
        "old-terminal-left-as-a-shell-loses-to-the-new-agent",
        "unmatched-name-falls-back-to-the-live-address",
        "a-gone-address-is-never-read-as-a-name",
        "an-address-shaped-name-resolves-as-a-name",
        "a-stream-never-matches-its-own-name",
        "restarted-remote-orchestrator",
        "remote-name-with-only-a-local-match-falls-back",
    ],
)
def test_a_stream_linked_by_name_follows_its_restarted_orchestrator(
    tmp_path: Path,
    orchestrators: list[dict[str, object]],
    stream_name: str,
    links: dict[str, str],
    expected_parent: str,
) -> None:
    # hc names the stream t48's parent t30, the session a stale link falls back to.
    raw_terminals = [
        _snapshot_terminal("t30", "docs-lead"),
        *orchestrators,
        _snapshot_terminal("t48", stream_name, parent="t30", labels=links),
    ]
    stand_in = _snapshot_hc(tmp_path, raw_terminals)

    places = map_projects(HcTerminalHost(binary=str(stand_in)).list_terminals())

    assert (places["t48"].parent, places["t48"].role) == (expected_parent, SessionRole.STREAM)
    assert places[expected_parent].role is SessionRole.ORCHESTRATOR


def test_a_name_shared_by_several_live_agents_is_warned_about_once() -> None:
    terminals = [
        make_terminal("t30", name="docs-lead"),
        make_terminal("t80", name="pair-lead"),
        make_terminal("t81", name="pair-lead"),
        make_terminal(
            "t82",
            name="stream-pair",
            parent="t30",
            linked_parent="t79",
            linked_parent_name="pair-lead",
            linked_parent_candidates=["t80", "t81"],
        ),
    ]
    handler = RecordingHandler()
    project_map_logger = logging.getLogger("herdrmap.backend.project_map")
    project_map_logger.addHandler(handler)
    try:
        first = map_projects(terminals)
        map_projects(terminals)
    finally:
        project_map_logger.removeHandler(handler)

    assert first["t82"].parent == "t30"
    warnings = [
        record
        for record in handler.records
        if record.levelno == logging.WARNING and "pair-lead" in record.getMessage()
    ]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    "args, exit_code, expected_label_calls",
    [
        (["link", "t60", "--to", "t48"], 13, []),
        (
            ["unlink", "t48"],
            0,
            [
                "label t48 herdrmap.linked= herdrmap.parent= herdrmap.parent-name= "
                "herdrmap.inbox-thread="
            ],
        ),
        (
            ["link", "t30", "--to", "t60"],
            0,
            ["label t30 herdrmap.linked=1 herdrmap.parent=t60 herdrmap.parent-name=acme-lead"],
        ),
        (
            ["link", "t48", "--to", "t31"],
            0,
            ["label t48 herdrmap.linked=1 herdrmap.parent=t31 herdrmap.parent-name="],
        ),
    ],
    ids=[
        "cycle-through-a-name-link-is-refused",
        "unlink-clears-both-parent-labels",
        "link-by-name",
        "relink-by-address-removes-the-name",
    ],
)
def test_link_and_unlink_see_links_recorded_by_name(
    tmp_path: Path, args: list[str], exit_code: int, expected_label_calls: list[str]
) -> None:
    stand_in = _snapshot_hc(
        tmp_path,
        [
            _FINISHED_LEAD,
            _snapshot_terminal("t30", "docs-lead"),
            _snapshot_terminal("t31", None),
            _snapshot_terminal("t60", "acme-lead"),
            _snapshot_terminal(
                "t48",
                "stream-checkout",
                parent="t7",
                labels={"herdrmap.parent": "t7", "herdrmap.parent-name": "acme-lead"},
            ),
        ],
    )
    app = create_app(
        hosts={"stand-in": lambda: HcTerminalHost(binary=str(stand_in))},
        default_host="stand-in",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
    )

    result = CliRunner().invoke(app, args)

    assert result.exit_code == exit_code, result.output
    label_calls = [call for call in _calls(tmp_path) if call.startswith("label")]
    assert label_calls == expected_label_calls
