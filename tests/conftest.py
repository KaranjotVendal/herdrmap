from __future__ import annotations

from pathlib import Path

import pytest

from herdmap.utils import logging as herdmap_logging
from herdmap.utils.config import HOST_ENV


@pytest.fixture(autouse=True)
def _isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Log records go to a throwaway file instead of ~/.herdmap/logs, and no test picks up a
    # host chosen in the developer's own shell.
    monkeypatch.setattr(herdmap_logging, "LOG_FILE", tmp_path / "logs" / "herdmap.log")
    monkeypatch.delenv(HOST_ENV, raising=False)
