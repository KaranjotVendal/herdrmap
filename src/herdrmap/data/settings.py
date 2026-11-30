from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import ValidationError

from herdrmap.core.models import WORKTREE_STALE_DAYS_DEFAULT, Settings
from herdrmap.utils.config import CONFIG_ENV, DEFAULT_CONFIG_RELATIVE_PATH
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_STALE_DAYS_KEY = "worktree_stale_days"
_REBUILDABLE_KEY = "worktree_rebuildable"


def config_path() -> Path:
    # HERDRMAP_CONFIG when set, else ~/.config/herdrmap/config.json.
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / DEFAULT_CONFIG_RELATIVE_PATH


def read_settings(path: Path | None = None) -> Settings:
    # The settings in the config file; the defaults when it is missing, and the defaults with
    # a warning when it cannot be read or is not valid. Never writes the file.
    settings_path = path if path is not None else config_path()
    try:
        text = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings()
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(f"config {settings_path} could not be read, using defaults: {e}")
        return Settings()
    try:
        document = json.loads(text)
        settings = Settings.model_validate(_without_invalid_worktree_keys(document, settings_path))
    except (ValueError, ValidationError) as e:
        logger.warning(f"config {settings_path} is not valid, using defaults: {e}")
        return Settings()
    app_folder = settings.app_worktree_folder
    trunks = {path.expanduser(): branch for path, branch in settings.worktree_trunks.items()}
    relative = [str(path) for path in trunks if not path.is_absolute()]
    if relative:
        logger.warning(
            f"config {settings_path}: worktree_trunks keys must be absolute or start with ~,"
            f" ignoring {', '.join(relative)}"
        )
    return settings.model_copy(
        update={
            "worktree_roots": [root.expanduser() for root in settings.worktree_roots],
            "app_worktree_folder": app_folder.expanduser() if app_folder is not None else None,
            "worktree_trunks": {
                path: branch for path, branch in trunks.items() if path.is_absolute()
            },
        }
    )


def _is_stale_days(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_name_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)


def _without_invalid_worktree_keys(document: object, settings_path: Path) -> object:
    # worktree_stale_days must be a whole number of at least 1 and worktree_rebuildable a list
    # of strings; a key that is not is warned about and dropped, so its default applies and
    # the rest of the config still counts.
    if not isinstance(document, dict):
        return document
    checks = {
        _STALE_DAYS_KEY: (
            _is_stale_days,
            f"must be a whole number of at least 1, using {WORKTREE_STALE_DAYS_DEFAULT}",
        ),
        _REBUILDABLE_KEY: (_is_name_list, "must be a list of names or patterns, ignoring it"),
    }
    invalid = [
        key
        for key, (is_valid, _problem) in checks.items()
        if key in document and not is_valid(document[key])
    ]
    for key in invalid:
        logger.warning(f"config {settings_path}: {key} {checks[key][1]}")
    return {key: entry for key, entry in document.items() if key not in invalid}
