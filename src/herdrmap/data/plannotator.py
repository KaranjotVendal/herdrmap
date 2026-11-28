from __future__ import annotations

import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from herdrmap.core.models import Attention, ThreadLink
from herdrmap.utils.config import ATTENTION_READ_TIMEOUT_SECONDS
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_PLANNOTATOR_BINARY = "plannotator"
_READ_THREAD_ARGUMENTS = ("inbox", "call", "read_thread")
_READ_WORKERS = 4


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def attention_from_listing(listing: str) -> dict[str, Attention] | None:
    # Each thread's open questions and actions from `read_thread` JSON
    # ({"threads": [{"thread_id", "questions": {"open", "actions"}}]}); None when the output
    # is not in that shape. A thread without readable counts is left out.
    try:
        document = json.loads(listing)
    except json.JSONDecodeError:
        return None
    threads = document.get("threads") if isinstance(document, dict) else None
    if not isinstance(threads, list):
        return None
    attention: dict[str, Attention] = {}
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        thread_id = thread.get("thread_id")
        questions = thread.get("questions")
        if not isinstance(thread_id, str) or not isinstance(questions, dict):
            continue
        open_questions = _count(questions.get("open"))
        actions = _count(questions.get("actions"))
        if open_questions is None or actions is None:
            continue
        attention[thread_id] = Attention(open_questions=open_questions, actions=actions)
    return attention


class PlannotatorAttentionSource:
    # The Plannotator Inbox implementation of AttentionSource: one read-only `read_thread`
    # call per distinct project folder. A failed read is left out; the first failure (a missing
    # program, a timeout, an error, unreadable output) is a warning and later ones are logged at
    # debug, so a page that refreshes every few seconds warns once.
    def __init__(
        self,
        binary: str = _PLANNOTATOR_BINARY,
        timeout: float = ATTENTION_READ_TIMEOUT_SECONDS,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._failure_reported = False
        self._failure_lock = threading.Lock()

    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]:
        folders = list(dict.fromkeys(link.folder for link in links))
        if not folders:
            return {}
        with ThreadPoolExecutor(max_workers=min(_READ_WORKERS, len(folders))) as executor:
            readings = list(executor.map(self._read_folder, folders))
        wanted = {link.thread_id for link in links}
        return {
            thread_id: attention
            for reading in readings
            for thread_id, attention in reading.items()
            if thread_id in wanted
        }

    def _read_folder(self, folder: Path) -> dict[str, Attention]:
        request = json.dumps({"asked_by": "anyone", "project_path": str(folder)})
        command = [self._binary, *_READ_THREAD_ARGUMENTS, request]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=self._timeout
            )
        except FileNotFoundError:
            self._report_failure(f"{self._binary} not found on PATH; Inbox attention unknown")
            return {}
        except subprocess.TimeoutExpired:
            self._report_failure(f"{self._binary} read_thread timed out after {self._timeout}s")
            return {}
        except OSError as e:
            self._report_failure(f"{self._binary} read_thread failed to run: {e}")
            return {}
        if completed.returncode != 0:
            self._report_failure(
                f"{self._binary} read_thread exited with code {completed.returncode}"
            )
            return {}
        attention = attention_from_listing(completed.stdout)
        if attention is None:
            self._report_failure(f"{self._binary} read_thread printed unreadable output")
            return {}
        return attention

    def _report_failure(self, message: str) -> None:
        # Reads run on several threads; the lock keeps the warning to one per source.
        with self._failure_lock:
            first = not self._failure_reported
            self._failure_reported = True
        if first:
            logger.warning(message)
        else:
            logger.debug(message)
