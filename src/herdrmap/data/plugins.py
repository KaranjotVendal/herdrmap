from __future__ import annotations

from collections.abc import Callable, Iterable
from importlib.metadata import entry_points
from typing import Protocol

from herdrmap.core.models import Settings
from herdrmap.core.seams import Plugin
from herdrmap.utils.config import PLUGIN_ENTRY_POINT_GROUP
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


class PluginEntryPoint(Protocol):
    # What the loader needs from an importlib.metadata entry point.
    @property
    def name(self) -> str: ...

    def load(self) -> object: ...


def installed_entry_points() -> list[PluginEntryPoint]:
    return list(entry_points(group=PLUGIN_ENTRY_POINT_GROUP))


def _plugin_from(entry_point: PluginEntryPoint, settings: Settings) -> Plugin | None:
    try:
        factory = entry_point.load()
        if not callable(factory):
            logger.warning(f"plugin {entry_point.name!r} skipped: its entry point is not callable")
            return None
        plugin = factory(settings)
    except Exception as e:  # noqa: BLE001 - a broken plugin must never stop herdrmap
        logger.warning(f"plugin {entry_point.name!r} skipped: it failed to load: {e!r}")
        return None
    if not isinstance(plugin, Plugin):
        logger.warning(f"plugin {entry_point.name!r} skipped: it is not a herdrmap plugin")
        return None
    return plugin


def load_plugins(
    settings: Settings,
    discover: Callable[[], Iterable[PluginEntryPoint]] = installed_entry_points,
) -> list[Plugin]:
    """The installed plugins the settings enable (all of them when `settings.plugins` is
    None), loaded and built with the settings. A plugin that fails to load is skipped with a
    warning; the only place herdrmap imports plugin code."""
    enabled = None if settings.plugins is None else set(settings.plugins)
    plugins: list[Plugin] = []
    names: set[str] = set()
    for entry_point in discover():
        if enabled is not None and entry_point.name not in enabled:
            logger.debug(f"plugin {entry_point.name!r} disabled in the config")
            continue
        plugin = _plugin_from(entry_point, settings)
        if plugin is None:
            continue
        if plugin.name in names:
            logger.warning(
                f"plugin {entry_point.name!r} skipped: another plugin is already named "
                f"{plugin.name!r}"
            )
            continue
        names.add(plugin.name)
        plugins.append(plugin)
    logger.debug(f"plugins loaded names={[plugin.name for plugin in plugins]}")
    return plugins
