from __future__ import annotations

from pathlib import Path

import pytest

from herdrmap.utils import logging as herdrmap_logging
from herdrmap.utils.config import ATTENTION_ENV, CONFIG_ENV, HOST_ENV


@pytest.fixture(autouse=True)
def _isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Log records go to a throwaway file instead of ~/.herdrmap/logs, and no test picks up a
    # host or attention source chosen in the developer's own shell.
    monkeypatch.setattr(herdrmap_logging, "LOG_FILE", tmp_path / "logs" / "herdrmap.log")
    monkeypatch.delenv(HOST_ENV, raising=False)
    monkeypatch.delenv(ATTENTION_ENV, raising=False)
    # No test reads the developer's config file or git config.
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "no-config.json"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Nor anything under the developer's home: herdrmap's caches, the terminal app's settings
    # and its worktree folder all resolve under a throwaway home.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERDR_APP_HOME", raising=False)
