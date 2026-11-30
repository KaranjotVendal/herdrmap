from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import ValidationError

from herdrmap.core.models import Settings
from herdrmap.utils.config import CONFIG_ENV, DEFAULT_CONFIG_RELATIVE_PATH
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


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
        settings = Settings.model_validate(json.loads(text))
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
