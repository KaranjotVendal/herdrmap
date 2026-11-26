from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from herdmap.core.errors import HostError
from herdmap.core.models import AgentStatus, Place, TerminalState
from herdmap.data.hc import HcTerminalHost, place_from_where, terminals_from_listing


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
    "binary", ["herdmap-test-missing-binary", "false"], ids=["missing", "fails"]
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
