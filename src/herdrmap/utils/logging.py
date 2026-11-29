from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

from herdrmap.utils.text import terminal_safe

LOG_DIR = Path.home() / ".herdrmap" / "logs"
LOG_FILE = LOG_DIR / "herdrmap.log"
LOG_FORMAT = "%(levelname)s | %(message)s | %(asctime)s | %(name)s | %(funcName)s"
LOG_LEVEL_ENV = "HERDRMAP_LOG_LEVEL"
DEFAULT_CONSOLE_LEVEL = logging.WARNING
# The log file rotates at about 1 MB, keeping herdrmap.log.1 to herdrmap.log.3.
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3


class _LazyFileHandler(logging.Handler):
    # A rotating file log that is opened on the first record, at LOG_FILE as it is then, so
    # importing a module never creates the log folder and tests can point LOG_FILE elsewhere.
    # When the file cannot be written (a read-only home, a sandbox) the handler turns itself
    # off and stays silent: a log write must never break or clutter the command.
    def __init__(self, level: int) -> None:
        super().__init__(level=level)
        self._file_handler: logging.handlers.RotatingFileHandler | None = None
        self._failed = False

    def _open(self) -> logging.handlers.RotatingFileHandler:
        log_file = LOG_FILE
        current = self._file_handler
        if current is not None and current.baseFilename == str(log_file.absolute()):
            return current
        if current is not None:
            current.close()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        opened = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        opened.setFormatter(self.formatter)
        self._file_handler = opened
        return opened

    def emit(self, record: logging.LogRecord) -> None:
        if self._failed:
            return
        try:
            file_handler = self._open()
            if file_handler.shouldRollover(record):
                file_handler.doRollover()
            # shouldRollover opens the stream when it is not open yet.
            stream = file_handler.stream
            if stream is not None:
                stream.write(self.format(record) + file_handler.terminator)
                stream.flush()
        except Exception:  # noqa: BLE001 - a log write must never break the command
            self._failed = True

    def close(self) -> None:
        if self._file_handler is not None:
            self._file_handler.close()
        super().close()


class _ConsoleFormatter(logging.Formatter):
    # The short form CLI messages use on stderr: "herdrmap: warning: <message>" (the level in
    # lower case), the message terminal_safe since it can quote session text. A traceback, if
    # any, follows on its own lines. The log file keeps LOG_FORMAT.
    def format(self, record: logging.LogRecord) -> str:
        line = f"herdrmap: {record.levelname.lower()}: {terminal_safe(record.getMessage())}"
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line


class _StderrHandler(logging.StreamHandler):
    # Writes to the current sys.stderr, looked up per record, so a test runner that swaps
    # stderr captures the output.
    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def _console_level() -> int:
    # The console level from HERDRMAP_LOG_LEVEL (a name such as DEBUG or INFO); WARNING when it
    # is unset or not a level name.
    level_name = os.environ.get(LOG_LEVEL_ENV, "").strip().upper()
    level = logging.getLevelNamesMapping().get(level_name)
    return level if level is not None else DEFAULT_CONSOLE_LEVEL


def initialise_logger(name: str, overwrite_level: int | None = None) -> logging.Logger:
    """Return a configured logger for `name`: everything to the log file (LOG_FORMAT), warnings
    and worse (or HERDRMAP_LOG_LEVEL) to stderr as "herdrmap: warning: <message>". Stdout is
    left to command output."""
    logger = logging.getLogger(name)

    if logger.handlers:
        # Idempotent: repeat calls return the same logger without stacking handlers.
        if overwrite_level is not None:
            logger.setLevel(overwrite_level)
        return logger

    logger.setLevel(overwrite_level if overwrite_level is not None else logging.DEBUG)
    logger.propagate = False

    formatter = logging.Formatter(LOG_FORMAT)

    file_handler = _LazyFileHandler(level=logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    console_handler = _StderrHandler(sys.stderr)
    console_handler.setLevel(_console_level())
    console_handler.setFormatter(_ConsoleFormatter())
    logger.addHandler(console_handler)

    return logger
