from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import NamedTuple

from herdrmap.core.models import Attention, ThreadLink
from herdrmap.utils.config import (
    ATTENTION_BACKOFF_SECONDS,
    ATTENTION_READ_TIMEOUT_SECONDS,
    ATTENTION_READ_WORKERS,
)
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_PLANNOTATOR_BINARY = "plannotator"
_READ_THREAD_ARGUMENTS = ("inbox", "call", "read_thread")
# The one message a by-id read asks for: only the thread's header is used. Its open_questions
# covers the whole thread (questions asked in older messages too), whatever the limit.
_READ_BY_ID_LIMIT = 1
# What `read_thread` prints on stderr for a thread id it does not know.
_THREAD_NOT_FOUND_CODE = "thread_not_found"
_OPEN_STATE = "open"
_ACTION_KIND = "action"


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def attention_from_listing(listing: str) -> dict[str, Attention] | None:
    # Each thread's open questions and actions from `read_thread` JSON
    # ({"threads": [{"thread_id", "questions": {"open", "actions"}}]}); None when the output
    # is not in that shape. The Inbox counts open action items inside questions.open, so the
    # open questions are open minus actions, never below zero (more actions than open items is
    # logged at debug). A thread without readable counts is left out.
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
        if actions > open_questions:
            logger.debug(
                f"read_thread listing: {thread_id} has {actions} actions but {open_questions} "
                "open items; counting no open questions"
            )
        attention[thread_id] = Attention(
            open_questions=max(open_questions - actions, 0), actions=actions
        )
    return attention


def attention_from_thread(reading: str, thread_id: str) -> Attention | None:
    # One thread's open questions and actions from `read_thread {"thread_id": ...}` JSON
    # ({"thread": {"thread_id", "open_questions": [{"key", "state", "kind", ...}]}}), counted as
    # attention_from_listing counts the listing: of the entries whose state is "open", those of
    # kind "action" are actions and the rest open questions. An entry the person picked but has
    # not sent ("picked") is in open_questions but in neither count, as in the listing. None
    # when the output is not in that shape, is about another thread, or has an entry without a
    # state.
    try:
        document = json.loads(reading)
    except json.JSONDecodeError:
        return None
    thread = document.get("thread") if isinstance(document, dict) else None
    if not isinstance(thread, dict) or thread.get("thread_id") != thread_id:
        return None
    entries = thread.get("open_questions")
    if not isinstance(entries, list):
        return None
    open_questions = 0
    actions = 0
    for entry in entries:
        state = entry.get("state") if isinstance(entry, dict) else None
        if not isinstance(state, str):
            return None
        if state != _OPEN_STATE:
            continue
        if entry.get("kind") == _ACTION_KIND:
            actions += 1
        else:
            open_questions += 1
    return Attention(open_questions=open_questions, actions=actions)


class _Backoff(NamedTuple):
    until: float
    generation: int


def _folder_key(folder: Path) -> str:
    return f"folder:{folder}"


def _thread_key(thread_id: str) -> str:
    return f"thread:{thread_id}"


class PlannotatorAttentionSource:
    # The Plannotator Inbox implementation of AttentionSource: one read-only `read_thread`
    # call per distinct project folder, then one by thread id for each linked thread those
    # listings did not have (a thread that belongs to another Inbox project), all on the same
    # worker pool. A thread is read by id only when every folder it was linked from was read
    # (a folder read that could not run or timed out leaves its threads unknown). The by-id
    # reads share one deadline (one timeout from when they start), and none starts after one has
    # timed out or could not run. A failed read is left out; the first failure (a missing
    # program, a timeout, an error, unreadable output) is a warning and later ones are logged at
    # debug, so a page that refreshes every few seconds warns once. A thread id the Inbox does
    # not know is left out with a debug line only.
    #
    # Backoff, per folder and per thread: a folder read or a by-id read that timed out or whose
    # program could not run is not called again until `backoff` seconds have passed on `clock`;
    # meanwhile that folder (or thread) is skipped at once (logged at debug) while the others
    # are read as usual, so a page server with one hung Inbox project neither waits a full
    # timeout on every refresh nor loses the attention of the projects that answer. A read that
    # completes (whatever its exit code or output) clears its own backoff, but only one set
    # before its run started: a newer one set by a run in parallel stays. The state is guarded
    # by a lock, since the page serves requests on several threads. An exit error or unreadable
    # output never starts a backoff.
    def __init__(
        self,
        binary: str = _PLANNOTATOR_BINARY,
        timeout: float = ATTENTION_READ_TIMEOUT_SECONDS,
        *,
        backoff: float = ATTENTION_BACKOFF_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._backoff = backoff
        self._clock = clock
        # By backoff key: until when it is skipped, and the generation that set it.
        self._backoffs: dict[str, _Backoff] = {}
        self._generation = 0
        self._backoff_lock = threading.Lock()
        self._failure_reported = False
        self._failure_lock = threading.Lock()

    def thread_attention(self, links: list[ThreadLink]) -> dict[str, Attention]:
        wanted = list(dict.fromkeys(link.thread_id for link in links))
        if not wanted:
            return {}
        with self._backoff_lock:
            run_generation = self._generation
        folders = [
            folder
            for folder in dict.fromkeys(link.folder for link in links)
            if not self._backing_off(_folder_key(folder), f"folder {folder}")
        ]
        workers = min(ATTENTION_READ_WORKERS, max(len(folders), len(wanted), 1))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            read_folder = partial(self._read_folder, run_generation=run_generation)
            readings = dict(zip(folders, executor.map(read_folder, folders), strict=True))
            found = {
                thread_id: attention
                for reading in readings.values()
                if reading is not None
                for thread_id, attention in reading.items()
                if thread_id in wanted
            }
            # Only threads whose folders were all read: a folder that was skipped, hung or could
            # not run says nothing, and a by-id read would most likely fail the same way.
            read_folders = {folder for folder, reading in readings.items() if reading is not None}
            unreadable = {link.thread_id for link in links if link.folder not in read_folders}
            missing = [
                thread_id
                for thread_id in wanted
                if thread_id not in found
                and thread_id not in unreadable
                and not self._backing_off(_thread_key(thread_id), f"thread {thread_id}")
            ]
            read_by_id = partial(
                self._read_thread,
                deadline=time.monotonic() + self._timeout,
                stopped=threading.Event(),
                run_generation=run_generation,
            )
            by_id = list(executor.map(read_by_id, missing))
        found.update(
            {
                thread_id: attention
                for thread_id, attention in zip(missing, by_id, strict=True)
                if attention is not None
            }
        )
        return found

    def _backing_off(self, key: str, what: str) -> bool:
        # True (logged at debug) while a backoff on `key` has time left.
        with self._backoff_lock:
            backoff = self._backoffs.get(key)
        if backoff is None:
            return False
        remaining = backoff.until - self._clock()
        if remaining <= 0:
            return False
        logger.debug(
            f"{self._binary} read_thread for {what} skipped: backing off for {remaining:.0f}s "
            "more after a read that timed out or could not run; its attention is unknown"
        )
        return True

    def _start_backoff(self, key: str, what: str) -> None:
        with self._backoff_lock:
            self._generation += 1
            self._backoffs[key] = _Backoff(
                until=self._clock() + self._backoff, generation=self._generation
            )
        logger.debug(f"{self._binary} reads for {what} paused for {self._backoff:g}s")

    def _end_backoff(self, key: str, run_generation: int) -> None:
        # A read of the run that started at `run_generation` completed: a backoff set before
        # that run ends, a newer one (set by a run in parallel) stays.
        with self._backoff_lock:
            backoff = self._backoffs.get(key)
            if backoff is not None and backoff.generation <= run_generation:
                del self._backoffs[key]

    def _read_folder(self, folder: Path, *, run_generation: int) -> dict[str, Attention] | None:
        # None when the program could not run or timed out (that folder backs off);
        # {} when it ran but failed or printed unreadable output (by-id reads may still work).
        key = _folder_key(folder)
        completed = self._call(
            {"asked_by": "anyone", "project_path": str(folder)}, timeout=self._timeout
        )
        if completed is None:
            self._start_backoff(key, f"folder {folder}")
            return None
        self._end_backoff(key, run_generation)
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

    def _read_thread(
        self,
        thread_id: str,
        *,
        deadline: float,
        stopped: threading.Event,
        run_generation: int,
    ) -> Attention | None:
        # One by-id read within the phase's shared `deadline`; skipped once `stopped` is set,
        # which a read that times out or cannot run sets for the reads after it (and backs off
        # its own thread).
        remaining = deadline - time.monotonic()
        if stopped.is_set() or remaining <= 0:
            logger.debug(f"{self._binary} read_thread {thread_id} skipped: by-id reads stopped")
            return None
        key = _thread_key(thread_id)
        completed = self._call(
            {"thread_id": thread_id, "asked_by": "anyone", "limit": _READ_BY_ID_LIMIT},
            timeout=remaining,
        )
        if completed is None:
            stopped.set()
            self._start_backoff(key, f"thread {thread_id}")
            return None
        self._end_backoff(key, run_generation)
        if completed.returncode != 0:
            if completed.stderr.lstrip().startswith(_THREAD_NOT_FOUND_CODE):
                logger.debug(f"{self._binary} read_thread: no thread {thread_id}")
                return None
            self._report_failure(
                f"{self._binary} read_thread {thread_id} exited with code {completed.returncode}"
            )
            return None
        attention = attention_from_thread(completed.stdout, thread_id)
        if attention is None:
            self._report_failure(
                f"{self._binary} read_thread {thread_id} printed unreadable output"
            )
        return attention

    def _call(
        self, request: dict[str, object], *, timeout: float
    ) -> subprocess.CompletedProcess[str] | None:
        # One read-only `read_thread` call; None (reported) when it could not run or timed out.
        command = [self._binary, *_READ_THREAD_ARGUMENTS, json.dumps(request)]
        try:
            return subprocess.run(
                command, capture_output=True, text=True, check=False, timeout=timeout
            )
        except FileNotFoundError:
            self._report_failure(f"{self._binary} not found on PATH; Inbox attention unknown")
        except subprocess.TimeoutExpired:
            self._report_failure(f"{self._binary} read_thread timed out after {timeout:.1f}s")
        except OSError as e:
            self._report_failure(f"{self._binary} read_thread failed to run: {e}")
        return None

    def _report_failure(self, message: str) -> None:
        # Reads run on several threads; the lock keeps the warning to one per source.
        with self._failure_lock:
            first = not self._failure_reported
            self._failure_reported = True
        if first:
            logger.warning(message)
        else:
            logger.debug(message)
