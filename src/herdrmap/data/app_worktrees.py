from __future__ import annotations

import json
import os
from pathlib import Path

from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# The Herdr app keeps new worktrees in one folder, laid out as <folder>/<repo>/<branch>. Its
# settings file names the folder under "worktrees.directory"; HERDR_APP_HOME moves the file.
_APP_HOME_ENV = "HERDR_APP_HOME"
_DEFAULT_APP_HOME_RELATIVE_PATH = ".config/herdr-app"
_SETTINGS_FILE = "settings.json"
_DEFAULT_WORKTREE_FOLDER_RELATIVE_PATH = ".herdr/worktrees"


def _settings_path() -> Path:
    override = os.environ.get(_APP_HOME_ENV)
    home = (
        Path(override).expanduser() if override else Path.home() / _DEFAULT_APP_HOME_RELATIVE_PATH
    )
    return home / _SETTINGS_FILE


def _configured_folder(document: object) -> str | None:
    # "worktrees": {"directory": ...}, or the flat key "worktrees.directory".
    if not isinstance(document, dict):
        raise ValueError("not a JSON object")
    worktrees = document.get("worktrees")
    folder = worktrees.get("directory") if isinstance(worktrees, dict) else None
    if folder is None:
        folder = document.get("worktrees.directory")
    if folder is not None and not isinstance(folder, str):
        raise ValueError("worktrees.directory is not a string")
    return folder or None


def app_worktree_folder() -> Path:
    # The folder the terminal app puts worktrees in, with ~ expanded: from its settings file,
    # else its default. A missing file is fine; an unreadable or malformed one logs one
    # warning and gives the default. Reads only.
    default = Path.home() / _DEFAULT_WORKTREE_FOLDER_RELATIVE_PATH
    settings_path = _settings_path()
    try:
        text = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as e:
        logger.warning(f"app settings {settings_path} could not be read: {e}")
        return default
    try:
        folder = _configured_folder(json.loads(text))
    except ValueError as e:
        logger.warning(f"app settings {settings_path} are not valid, using {default}: {e}")
        return default
    return Path(folder).expanduser() if folder is not None else default
