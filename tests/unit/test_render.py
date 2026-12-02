from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest
import typer
from herdrmap_fakes import FakeAttentionSource, FakeBranchReader, FakeTerminalHost, make_terminal
from typer.testing import CliRunner, Result

from herdrmap.core.models import Attention, FolderProblem, Place, Terminal, TerminalState
from herdrmap.frontend.app import create_app
from herdrmap.utils.config import TEXT_COLUMN_MAX_CELLS
from herdrmap.utils.text import ELLIPSIS, display_width

_SHOP = Path("/home/dev/acme-shop")
_LONG_BRANCH = "feature/" + "checkout-" * 20

runner = CliRunner()


def _invoke(
    terminals: list[Terminal],
    *args: str,
    branch_reader: FakeBranchReader | None = None,
    attention: dict[str, Attention] | None = None,
) -> Result:
    host = FakeTerminalHost(terminals=terminals)
    app: typer.Typer = create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=branch_reader or FakeBranchReader(),
        attention_sources={"fake": lambda: FakeAttentionSource(attention=attention or {})},
        default_attention_source="fake",
    )
    return runner.invoke(app, ["--host", "fake", *args])


def _control_characters(text: str) -> list[str]:
    # Every control character in `text` other than the line breaks between output lines.
    return [
        character
        for character in text
        if character != "\n" and unicodedata.category(character) == "Cc"
    ]


@pytest.mark.parametrize(
    "name, shown",
    [
        ("stream-\x1b[31mred\x1b[0m", "stream-\\x1b[31mred\\x1b[0m"),
        ("stream-multi\nline", "stream-multi\\nline"),
        ("stream-\rcarriage", "stream-\\rcarriage"),
        ("stream-\ttab", "stream-\\ttab"),
        ("stream-\x7fdel-\x9bc1", "stream-\\x7fdel-\\x9bc1"),
        ("stream-\u202eflipped", "stream-\\u202eflipped"),
    ],
    ids=["esc", "lf", "cr", "tab", "del-and-c1", "bidi-override"],
)
@pytest.mark.parametrize("command", [["map"], ["show", "t48"]], ids=["map", "show"])
def test_session_text_never_sends_control_characters_to_the_terminal(
    name: str, shown: str, command: list[str]
) -> None:
    terminals = [
        make_terminal("t7", name="acme-lead", place=Place(space="acme\x1b]0;title\x07"), cwd=_SHOP),
        make_terminal("t48", name=name, cwd=_SHOP, parent="t7"),
    ]

    result = _invoke(terminals, *command)

    assert result.exit_code == 0
    assert _control_characters(result.stdout) == []
    assert shown in result.stdout


def test_json_keeps_session_text_exactly() -> None:
    name = "stream-\x1b[31mred\nline"
    terminals = [
        make_terminal("t7", name="acme-lead", cwd=_SHOP),
        make_terminal("t48", name=name, cwd=_SHOP, parent="t7"),
    ]

    result = _invoke(terminals, "map", "--json")

    [project] = json.loads(result.stdout)["projects"]
    assert [session["name"] for session in project["sessions"]] == ["acme-lead", name]


def test_a_folder_warning_never_sends_control_characters() -> None:
    gone = Path("/home/dev/acme-shop-\x1b[2Jgone")
    terminals = [make_terminal("t30", name="docs\x1b[1m", cwd=gone)]

    result = _invoke(
        terminals, "map", branch_reader=FakeBranchReader(problems={gone: FolderProblem.MISSING})
    )

    assert _control_characters(result.stderr) == []
    assert "docs\\x1b[1m" in result.stderr


@pytest.mark.parametrize(
    "name",
    ["漢字の名前", "stream-🚀-launch", "cafe\u0301-cre\u0300me", "zero\u200bwidth"],
    ids=["cjk", "emoji", "combining-marks", "zero-width"],
)
def test_map_columns_line_up_by_display_width(name: str) -> None:
    terminals = [
        make_terminal("t7", name="acme-lead", cwd=_SHOP),
        make_terminal("t48", name=name, cwd=_SHOP, parent="t7"),
    ]

    lines = _invoke(terminals, "map").stdout.splitlines()

    agent_columns = [display_width(line.partition("claude-code")[0]) for line in lines[1:3]]
    assert agent_columns[0] == agent_columns[1]


def test_long_names_and_branches_are_cut_to_the_column_maximum() -> None:
    long_name = "stream-" + "x" * 293
    terminals = [
        make_terminal("t7", name="acme-lead", cwd=_SHOP),
        make_terminal("t48", name=long_name, cwd=_SHOP, parent="t7"),
    ]

    result = _invoke(
        terminals, "map", branch_reader=FakeBranchReader(branches={_SHOP: _LONG_BRANCH})
    )

    row = result.stdout.splitlines()[2]
    name_cell, _, rest = row.strip().partition("t48")[2].strip().partition("  ")
    assert display_width(name_cell) == TEXT_COLUMN_MAX_CELLS
    assert name_cell.endswith(ELLIPSIS)
    branch_cell = rest.split()[-1]
    assert display_width(branch_cell) == TEXT_COLUMN_MAX_CELLS
    assert branch_cell.endswith(ELLIPSIS)
    assert len(long_name) == 300
    assert long_name in _invoke(terminals, "map", "--json").stdout


@pytest.mark.parametrize(
    "state, shown",
    [
        (TerminalState.FINISHED, "  attention: not checked (finished)"),
        (TerminalState.LIVE, "  attention: unknown"),
    ],
    ids=["finished", "live-unreadable"],
)
def test_show_says_why_a_threads_attention_is_missing(state: TerminalState, shown: str) -> None:
    terminals = [
        make_terminal("t32", name="old-stream", cwd=_SHOP, state=state, inbox_thread="msg_01OLD")
    ]

    result = _invoke(terminals, "show", "t32")

    assert result.exit_code == 0
    assert shown in result.stdout.splitlines()


def test_show_names_the_workset_parent(tmp_path: Path) -> None:
    folder = tmp_path / "acme-shop"
    workset = folder / ".sessions" / "stream-checkout" / "workset.md"
    workset.parent.mkdir(parents=True)
    workset.write_text("Session: stream-checkout\nParent: acme-shop-orchestrator\n")
    terminals = [make_terminal("t48", name="stream-checkout", cwd=folder)]

    result = _invoke(terminals, "show", "t48")

    assert result.exit_code == 0
    assert "  workset parent: acme-shop-orchestrator" in result.stdout.splitlines()


def test_map_lists_home_bases_before_projects() -> None:
    terminals = [
        make_terminal("t1", name="lead", cwd=Path("/home/dev/lead"), marked_orchestrator=True),
        make_terminal("t2", name="shop-lead", cwd=_SHOP, parent="t1", marked_orchestrator=True),
        make_terminal("t3", name="stream-checkout", cwd=_SHOP, parent="t2"),
    ]

    result = _invoke(terminals, "map")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "home bases",
        "  t1    lead             claude-code  idle  -",
        "",
        "acme-shop",
        "  t2    shop-lead        claude-code  idle  -",
        "    t3  stream-checkout  claude-code  idle  -",
    ]
