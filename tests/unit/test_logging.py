from __future__ import annotations

import logging
from pathlib import Path

import pytest

from herdrmap.utils import logging as herdrmap_logging
from herdrmap.utils.logging import LOG_LEVEL_ENV, initialise_logger


def test_the_log_folder_is_made_on_the_first_record_only(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "herdrmap.log"
    logger = initialise_logger("herdrmap.test_lazy_folder")

    assert not log_file.parent.exists()
    logger.debug("first record")

    assert "DEBUG | first record |" in log_file.read_text()
    assert log_file == herdrmap_logging.LOG_FILE


@pytest.mark.parametrize(
    "level_name, expected",
    [
        (None, logging.WARNING),
        ("debug", logging.DEBUG),
        ("INFO", logging.INFO),
        ("loud", logging.WARNING),
    ],
    ids=["unset", "lowercase", "uppercase", "not-a-level"],
)
def test_the_console_level_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, level_name: str | None, expected: int
) -> None:
    if level_name is not None:
        monkeypatch.setenv(LOG_LEVEL_ENV, level_name)

    logger = initialise_logger(f"herdrmap.test_console_level_{level_name}")

    assert [handler.level for handler in logger.handlers] == [logging.DEBUG, expected]


def test_an_unwritable_log_file_is_silently_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    monkeypatch.setattr(herdrmap_logging, "LOG_FILE", blocker / "logs" / "herdrmap.log")
    logger = initialise_logger("herdrmap.test_unwritable")

    logger.debug("first record")
    logger.debug("second record")

    assert capsys.readouterr().err == ""


def test_the_log_file_rotates_and_keeps_three_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(herdrmap_logging, "LOG_MAX_BYTES", 300)
    logger = initialise_logger("herdrmap.test_rotation")

    for idx in range(40):
        logger.debug(f"record {idx}")

    log_folder = tmp_path / "logs"
    assert sorted(path.name for path in log_folder.iterdir()) == [
        "herdrmap.log",
        "herdrmap.log.1",
        "herdrmap.log.2",
        "herdrmap.log.3",
    ]
    assert "record 39" in (log_folder / "herdrmap.log").read_text()


def test_stderr_gets_the_short_form_and_the_file_the_full_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = initialise_logger("herdrmap.test_console_form")

    logger.warning("plannotator read_thread timed out after 10.0s")
    logger.info("not shown on stderr")

    assert capsys.readouterr().err == (
        "herdrmap: warning: plannotator read_thread timed out after 10.0s\n"
    )
    file_lines = (tmp_path / "logs" / "herdrmap.log").read_text().splitlines()
    assert file_lines[0].startswith("WARNING | plannotator read_thread timed out after 10.0s | ")
    assert file_lines[0].endswith(
        " | herdrmap.test_console_form | test_stderr_gets_the_short_form_and_the_file_the_full_one"
    )


def test_stderr_messages_are_terminal_safe(capsys: pytest.CaptureFixture[str]) -> None:
    logger = initialise_logger("herdrmap.test_console_safe")

    logger.warning("session stream-\x1b[31mred\nline")

    assert capsys.readouterr().err == "herdrmap: warning: session stream-\\x1b[31mred\\nline\n"
