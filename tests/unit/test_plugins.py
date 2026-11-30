from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import typer
from herdrmap_fakes import (
    FakeAttentionSource,
    FakeBranchReader,
    FakeTerminalHost,
    RecordingHandler,
    make_terminal,
)
from typer.testing import CliRunner

from herdrmap.backend.graph import read_graph
from herdrmap.core.models import (
    Badge,
    BadgeTone,
    Place,
    PluginContribution,
    Settings,
    Terminal,
)
from herdrmap.data.plugins import load_plugins
from herdrmap.data.settings import read_settings
from herdrmap.frontend.app import create_app
from herdrmap.frontend.page import page_html
from herdrmap.utils.config import CONFIG_ENV


@dataclass
class FakePlugin:
    # A plugin that tags every terminal; `fails` makes contribute raise.
    plugin_name: str = "tagger"
    fails: bool = False
    seen: list[list[str]] = field(default_factory=list)
    group: typer.Typer | None = None

    @property
    def name(self) -> str:
        return self.plugin_name

    def contribute(self, terminals: list[Terminal]) -> PluginContribution:
        self.seen.append([terminal.address for terminal in terminals])
        if self.fails:
            raise RuntimeError("tagger broke")
        return PluginContribution(
            extras={terminal.address: {"tag": f"tag-{terminal.address}"} for terminal in terminals},
            badges={
                terminal.address: [Badge(label=f"tag {terminal.address}", tone=BadgeTone.GOOD)]
                for terminal in terminals
            },
        )

    def command_group(self) -> typer.Typer | None:
        return self.group


@dataclass
class FakeEntryPoint:
    name: str
    target: object

    def load(self) -> object:
        if isinstance(self.target, Exception):
            raise self.target
        return self.target


def _factory(settings: Settings) -> FakePlugin:
    return FakePlugin(plugin_name="tagger")


def _broken_factory(settings: Settings) -> FakePlugin:
    raise RuntimeError("cannot start")


def _not_a_plugin(settings: Settings) -> object:
    return object()


def _recording(logger_name: str) -> RecordingHandler:
    handler = RecordingHandler()
    logging.getLogger(logger_name).addHandler(handler)
    return handler


def test_plugins_are_found_through_entry_points_and_built_with_the_settings() -> None:
    settings = Settings(worktree_roots=[Path("/home/dev")])
    received: list[Settings] = []

    def recording_factory(given: Settings) -> FakePlugin:
        received.append(given)
        return FakePlugin()

    plugins = load_plugins(settings, lambda: [FakeEntryPoint("tagger", recording_factory)])

    assert [plugin.name for plugin in plugins] == ["tagger"]
    assert received == [settings]


@pytest.mark.parametrize(
    "enabled, expected",
    [(None, ["tagger", "other"]), (["other"], ["other"]), ([], [])],
    ids=["default-all", "only-listed", "none"],
)
def test_the_config_enables_plugins_by_name(enabled: list[str] | None, expected: list[str]) -> None:
    entry_points = [
        FakeEntryPoint("tagger", _factory),
        FakeEntryPoint("other", lambda settings: FakePlugin(plugin_name="other")),
    ]

    plugins = load_plugins(Settings(plugins=enabled), lambda: entry_points)

    assert [plugin.name for plugin in plugins] == expected


@pytest.mark.parametrize(
    "target",
    [ImportError("no module named acme_plugin"), _broken_factory, _not_a_plugin, "not callable"],
    ids=["import-fails", "factory-raises", "not-a-plugin", "not-callable"],
)
def test_a_broken_plugin_is_skipped_with_a_warning(target: object) -> None:
    handler = _recording("herdrmap.data.plugins")
    try:
        plugins = load_plugins(
            Settings(),
            lambda: [FakeEntryPoint("broken", target), FakeEntryPoint("tagger", _factory)],
        )
    finally:
        logging.getLogger("herdrmap.data.plugins").removeHandler(handler)

    assert [plugin.name for plugin in plugins] == ["tagger"]
    warnings = [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "'broken' skipped" in warnings[0]


@pytest.mark.parametrize(
    "content, expected",
    [
        (None, Settings()),
        (
            '{"plugins": ["worktree"], "worktree_roots": ["/home/dev/code"]}',
            Settings(plugins=["worktree"], worktree_roots=[Path("/home/dev/code")]),
        ),
        ('{"worktree_fetch": true}', Settings(worktree_fetch=True)),
        (
            '{"worktree_trunks": {"~/acme-shop": "origin/release-2", "/srv/acme": "release-2"}}',
            Settings(
                worktree_trunks={
                    Path("/home/dev/acme-shop"): "origin/release-2",
                    Path("/srv/acme"): "release-2",
                }
            ),
        ),
        (
            '{"worktree_stale_days": 7, "worktree_rebuildable": ["*.sqlite", "fixtures"]}',
            Settings(worktree_stale_days=7, worktree_rebuildable=["*.sqlite", "fixtures"]),
        ),
        ("not json", Settings()),
        ('{"plugins": "worktree"}', Settings()),
    ],
    ids=[
        "missing",
        "valid",
        "fetch-turned-on",
        "trunks",
        "stale-days-and-rebuildable",
        "invalid-json",
        "wrong-shape",
    ],
)
def test_settings_come_from_the_config_file_named_by_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None, expected: Settings
) -> None:
    config = tmp_path / "herdrmap-config.json"
    if content is not None:
        config.write_text(content)
    monkeypatch.setenv(CONFIG_ENV, str(config))
    monkeypatch.setenv("HOME", "/home/dev")

    assert read_settings() == expected


def test_relative_worktree_trunk_keys_are_ignored_with_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "herdrmap-config.json"
    config.write_text(
        json.dumps(
            {
                "worktree_trunks": {
                    "acme-shop": "release-2",
                    "code/acme-cart": "release-2",
                    "/home/dev/acme-shop": "origin/release-2",
                }
            }
        )
    )
    monkeypatch.setenv(CONFIG_ENV, str(config))
    handler = _recording("herdrmap.data.settings")
    try:
        settings = read_settings()
    finally:
        logging.getLogger("herdrmap.data.settings").removeHandler(handler)

    assert settings.worktree_trunks == {Path("/home/dev/acme-shop"): "origin/release-2"}
    warnings = [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ]
    assert warnings == [
        f"config {config}: worktree_trunks keys must be absolute or start with ~, ignoring "
        "acme-shop, code/acme-cart"
    ]


@pytest.mark.parametrize(
    "key, value, warning",
    [
        ("worktree_stale_days", 0, "must be a whole number of at least 1, using 30"),
        ("worktree_stale_days", -3, "must be a whole number of at least 1, using 30"),
        ("worktree_stale_days", "30", "must be a whole number of at least 1, using 30"),
        ("worktree_stale_days", True, "must be a whole number of at least 1, using 30"),
        ("worktree_stale_days", 2.5, "must be a whole number of at least 1, using 30"),
        ("worktree_rebuildable", "fixtures", "must be a list of names or patterns, ignoring it"),
        (
            "worktree_rebuildable",
            ["fixtures", 3],
            "must be a list of names or patterns, ignoring it",
        ),
    ],
    ids=[
        "stale-zero",
        "stale-negative",
        "stale-text",
        "stale-boolean",
        "stale-fraction",
        "rebuildable-text",
        "rebuildable-number-inside",
    ],
)
def test_a_wrong_worktree_setting_is_warned_about_and_its_default_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: object, warning: str
) -> None:
    config = tmp_path / "herdrmap-config.json"
    config.write_text(json.dumps({key: value, "worktree_fetch": True}))
    monkeypatch.setenv(CONFIG_ENV, str(config))
    handler = _recording("herdrmap.data.settings")
    try:
        settings = read_settings()
    finally:
        logging.getLogger("herdrmap.data.settings").removeHandler(handler)

    assert settings == Settings(worktree_fetch=True)
    warnings = [
        record.getMessage() for record in handler.records if record.levelno == logging.WARNING
    ]
    assert warnings == [f"config {config}: {key} {warning}"]


_TERMINALS = [
    make_terminal("t7", name="acme-lead", place=Place(space="acme-shop")),
    make_terminal("t48", name="stream-checkout", parent="t7"),
]


def _app(*plugins: FakePlugin) -> typer.Typer:
    host = FakeTerminalHost(terminals=list(_TERMINALS))
    return create_app(
        hosts={"fake": lambda: host},
        default_host="fake",
        branch_reader=FakeBranchReader(),
        attention_sources={"fake": FakeAttentionSource},
        default_attention_source="fake",
        plugins=list(plugins),
    )


def test_map_json_carries_plugin_extras_under_each_session_by_plugin_name() -> None:
    result = CliRunner().invoke(_app(FakePlugin()), ["map", "--json"])

    document = json.loads(result.stdout)
    assert document["version"] == 3
    sessions = document["projects"][0]["sessions"]
    assert [session["extras"] for session in sessions] == [
        {"tagger": {"tag": "tag-t7"}},
        {"tagger": {"tag": "tag-t48"}},
    ]


def test_show_json_carries_plugin_extras() -> None:
    result = CliRunner().invoke(_app(FakePlugin()), ["show", "t48", "--json"])

    assert json.loads(result.stdout)["session"]["extras"] == {"tagger": {"tag": "tag-t48"}}


@pytest.mark.parametrize(
    "arguments, sessions_of",
    [
        (["map", "--json"], lambda document: document["projects"][0]["sessions"]),
        (["show", "t48", "--json"], lambda document: [document["session"]]),
    ],
    ids=["map", "show"],
)
def test_no_extras_calls_no_plugin_and_leaves_extras_empty(
    arguments: list[str], sessions_of: Callable[[dict[str, Any]], list[dict[str, Any]]]
) -> None:
    plugin = FakePlugin()

    result = CliRunner().invoke(_app(plugin), [*arguments, "--no-extras"])

    assert result.exit_code == 0
    assert plugin.seen == []
    document = json.loads(result.stdout)
    assert document["version"] == 3
    assert all(session["extras"] == {} for session in sessions_of(document))


@pytest.mark.parametrize(
    "arguments", [["map", "--json"], ["show", "t48", "--json"]], ids=["map", "show"]
)
def test_without_no_extras_the_plugin_is_called_once(arguments: list[str]) -> None:
    plugin = FakePlugin()

    result = CliRunner().invoke(_app(plugin), arguments)

    assert result.exit_code == 0
    assert plugin.seen == [["t7", "t48"]]


def test_a_plugin_that_fails_is_skipped_and_the_map_still_prints() -> None:
    handler = _recording("herdrmap.backend.herd_map")
    try:
        result = CliRunner().invoke(
            _app(FakePlugin(plugin_name="broken", fails=True), FakePlugin()), ["map", "--json"]
        )
    finally:
        logging.getLogger("herdrmap.backend.herd_map").removeHandler(handler)

    assert result.exit_code == 0
    sessions = json.loads(result.stdout)["projects"][0]["sessions"]
    assert sessions[0]["extras"] == {"tagger": {"tag": "tag-t7"}}
    assert any("'broken' skipped" in record.getMessage() for record in handler.records)


def test_plugin_badges_reach_the_page_cards() -> None:
    host = FakeTerminalHost(terminals=list(_TERMINALS))

    graph = read_graph(host, FakeBranchReader(), FakeAttentionSource(), [FakePlugin()])

    cards = graph.projects[0].cards
    assert [card.badges for card in cards] == [
        [Badge(label="tag t7", tone=BadgeTone.GOOD)],
        [Badge(label="tag t48", tone=BadgeTone.GOOD)],
    ]
    assert '"badges":[{"label":"tag t7","tone":"good","short":null,"detail":null}]' in page_html(
        graph, live=False
    )


def test_a_plugin_command_group_is_mounted_under_its_name() -> None:
    group = typer.Typer()

    @group.command("hello")
    def hello() -> None:
        typer.echo("hello from the tagger")

    @group.command("other")
    def other() -> None:
        typer.echo("other")

    result = CliRunner().invoke(_app(FakePlugin(group=group)), ["tagger", "hello"])

    assert result.stdout == "hello from the tagger\n"


def test_a_plugin_named_like_a_built_in_command_does_not_replace_it() -> None:
    group = typer.Typer()

    @group.command("x")
    def replaced() -> None:
        typer.echo("replaced")

    result = CliRunner().invoke(_app(FakePlugin(plugin_name="map", group=group)), ["map"])

    assert result.exit_code == 0
    assert "replaced" not in result.stdout


def test_a_second_plugin_with_the_same_name_is_skipped_with_a_warning() -> None:
    handler = _recording("herdrmap.data.plugins")
    try:
        plugins = load_plugins(
            Settings(),
            lambda: [FakeEntryPoint("tagger", _factory), FakeEntryPoint("tagger-copy", _factory)],
        )
    finally:
        logging.getLogger("herdrmap.data.plugins").removeHandler(handler)

    assert [plugin.name for plugin in plugins] == ["tagger"]
    assert any("'tagger-copy' skipped" in record.getMessage() for record in handler.records)


def test_a_config_file_that_is_not_utf8_falls_back_to_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "herdrmap-config.json"
    config.write_bytes(b'{"plugins": ["\xff\xfe"]}')
    monkeypatch.setenv(CONFIG_ENV, str(config))
    handler = _recording("herdrmap.data.settings")
    try:
        settings = read_settings()
    finally:
        logging.getLogger("herdrmap.data.settings").removeHandler(handler)

    assert settings == Settings()
    assert any("using defaults" in record.getMessage() for record in handler.records)
