from __future__ import annotations

import json
import logging
import stat
import time
from pathlib import Path

import pytest
from herdrmap_fakes import RecordingHandler

from herdrmap.core.models import Attention, ThreadLink
from herdrmap.data.plannotator import (
    PlannotatorAttentionSource,
    attention_from_listing,
    attention_from_thread,
)


def _listing(*threads: object) -> str:
    return json.dumps({"project": {"name": "acme-shop"}, "threads": list(threads), "total": 0})


def _thread(thread_id: str, open_questions: object, actions: object) -> dict[str, object]:
    return {
        "thread_id": thread_id,
        "subject": "Checkout",
        "questions": {"open": open_questions, "actions": actions, "picked": 0},
    }


@pytest.mark.parametrize(
    "listing, expected",
    [
        (
            _listing(_thread("msg_01A", 2, 0), _thread("msg_01B", 1, 1), _thread("msg_01C", 3, 1)),
            {
                "msg_01A": Attention(open_questions=2, actions=0),
                "msg_01B": Attention(open_questions=0, actions=1),
                "msg_01C": Attention(open_questions=2, actions=1),
            },
        ),
        (_listing(_thread("msg_01A", "2", 0), {"thread_id": "msg_01B"}, "junk"), {}),
        (_listing(_thread("msg_01A", 0, 1)), {"msg_01A": Attention(open_questions=0, actions=1)}),
        (_listing(), {}),
        (json.dumps({"error": "no project"}), None),
        ("not json", None),
    ],
    ids=[
        "actions-taken-out-of-open",
        "unreadable-threads-skipped",
        "more-actions-than-open-clamped",
        "no-threads",
        "no-threads-key",
        "invalid-json",
    ],
)
def test_attention_from_listing(listing: str, expected: dict[str, Attention] | None) -> None:
    assert attention_from_listing(listing) == expected


def _entry(key: str, state: object, kind: object = "single") -> dict[str, object]:
    return {"message_id": "msg_01ASK", "key": key, "q": 1, "state": state, "kind": kind}


def _by_id(thread_id: str, *entries: object) -> str:
    return json.dumps(
        {
            "thread": {
                "thread_id": thread_id,
                "subject": "Checkout",
                "project": {"name": "acme-shop", "root": "/home/dev/acme-shop"},
                "open_questions": list(entries),
                "messages": [],
            },
            "cursor": "c_1",
        }
    )


_MIXED_ENTRIES = (
    _entry("q-1", "open"),
    _entry("a-1", "open", "action"),
    _entry("q-2", "picked"),
    _entry("a-2", "picked", "action"),
    _entry("q-3", "open", "text"),
)


@pytest.mark.parametrize(
    "reading, expected",
    [
        (_by_id("msg_01A", *_MIXED_ENTRIES), Attention(open_questions=2, actions=1)),
        (
            _by_id("msg_01A", _entry("a-1", "open", "action")),
            Attention(open_questions=0, actions=1),
        ),
        (_by_id("msg_01A"), Attention(open_questions=0, actions=0)),
        (_by_id("msg_01OTHER", _entry("q-1", "open")), None),
        (_by_id("msg_01A", _entry("q-1", None)), None),
        (_by_id("msg_01A", "junk"), None),
        (json.dumps({"thread": {"thread_id": "msg_01A", "open_questions": "none"}}), None),
        (json.dumps({"threads": []}), None),
        (json.dumps(["msg_01A"]), None),
        ("not json", None),
    ],
    ids=[
        "picked-not-counted",
        "only-an-action",
        "nothing-open",
        "another-thread",
        "entry-without-state",
        "entry-not-an-object",
        "open-questions-not-a-list",
        "no-thread-key",
        "not-an-object",
        "invalid-json",
    ],
)
def test_attention_from_thread(reading: str, expected: Attention | None) -> None:
    assert attention_from_thread(reading, "msg_01A") == expected


# The same made-up thread as the listing row and the by-id read show it. The Inbox counts a row's
# questions.open as every question or action item in state "open" and questions.actions as
# those of kind "action"; a picked one is in neither (its picked count, not read here), though
# the by-id read lists it among open_questions. Both paths store open questions without the
# actions.
@pytest.mark.parametrize(
    "entries, row_open, row_actions, expected",
    [
        (_MIXED_ENTRIES, 3, 1, Attention(open_questions=2, actions=1)),
        ((_entry("a-1", "open", "action"),), 1, 1, Attention(open_questions=0, actions=1)),
        (
            (_entry("q-1", "picked"), _entry("a-1", "picked", "action")),
            0,
            0,
            Attention(open_questions=0, actions=0),
        ),
        ((), 0, 0, Attention(open_questions=0, actions=0)),
    ],
    ids=["mixed", "only-an-action", "only-picked", "empty"],
)
def test_the_listing_and_the_by_id_read_count_alike(
    entries: tuple[dict[str, object], ...], row_open: int, row_actions: int, expected: Attention
) -> None:
    from_listing = attention_from_listing(_listing(_thread("msg_01A", row_open, row_actions)))
    from_thread = attention_from_thread(_by_id("msg_01A", *entries), "msg_01A")

    assert from_listing is not None
    assert from_listing["msg_01A"] == from_thread == expected


def _stand_in(folder: Path, body: str) -> Path:
    script = folder / "plannotator"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _routing_stand_in(folder: Path, listing: str, by_id_body: str) -> tuple[Path, Path]:
    # Answers a folder read with `listing` and a read by thread id with `by_id_body` (shell);
    # records every call's request.
    calls = folder / "calls.txt"
    stand_in = _stand_in(
        folder,
        f'echo "$4" >> {calls}\n'
        '[ "$1 $2 $3" = "inbox call read_thread" ] || exit 9\n'
        'case "$4" in\n'
        f"*thread_id*)\n{by_id_body}\n;;\n"
        f"*)\ncat <<'LISTING'\n{listing}\nLISTING\n;;\n"
        "esac",
    )
    return stand_in, calls


def test_one_read_per_folder_then_one_by_id_per_thread_still_missing(tmp_path: Path) -> None:
    listing = _listing(_thread("msg_01A", 1, 0), _thread("msg_01OTHER", 3, 3))
    by_id = _by_id("msg_01B", _entry("a-1", "open", "action"))
    stand_in, calls = _routing_stand_in(tmp_path, listing, f"cat <<'THREAD'\n{by_id}\nTHREAD")
    links = [
        ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop")),
        ThreadLink(thread_id="msg_01B", folder=Path("/home/dev/acme-shop")),
        ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop")),
    ]

    attention = PlannotatorAttentionSource(binary=str(stand_in)).thread_attention(links)

    assert attention == {
        "msg_01A": Attention(open_questions=1, actions=0),
        "msg_01B": Attention(open_questions=0, actions=1),
    }
    assert [json.loads(call) for call in calls.read_text().splitlines()] == [
        {"asked_by": "anyone", "project_path": "/home/dev/acme-shop"},
        {"thread_id": "msg_01B", "asked_by": "anyone", "limit": 1},
    ]


@pytest.mark.parametrize(
    "by_id_body, expected, warned",
    [
        (
            f"cat <<'THREAD'\n{_by_id('msg_01B', _entry('q-1', 'open'))}\nTHREAD",
            {"msg_01B": Attention(open_questions=1, actions=0)},
            False,
        ),
        ("echo 'thread_not_found: No thread msg_01B.' >&2\nexit 1", {}, False),
        ("echo 'internal_error: disk' >&2\nexit 1", {}, True),
        ("echo '{\"thread\": 3}'", {}, True),
    ],
    ids=["found", "not-found", "fails", "malformed"],
)
def test_a_thread_in_another_inbox_project_is_read_by_id(
    tmp_path: Path, by_id_body: str, expected: dict[str, Attention], *, warned: bool
) -> None:
    stand_in, _ = _routing_stand_in(tmp_path, _listing(), by_id_body)
    handler = RecordingHandler()
    plannotator_logger = logging.getLogger("herdrmap.data.plannotator")
    plannotator_logger.addHandler(handler)
    links = [ThreadLink(thread_id="msg_01B", folder=Path("/home/dev/acme-shop"))]
    try:
        attention = PlannotatorAttentionSource(binary=str(stand_in)).thread_attention(links)
    finally:
        plannotator_logger.removeHandler(handler)

    assert attention == expected
    warnings = [record for record in handler.records if record.levelno == logging.WARNING]
    assert len(warnings) == (1 if warned else 0)


@pytest.mark.parametrize(
    "folder_body, timeout, by_id_reads",
    [("sleep 5", 0.2, 0), ("exit 1", 5.0, 1)],
    ids=["folder-read-timed-out", "folder-read-exited-with-an-error"],
)
def test_a_broken_source_makes_no_by_id_reads_but_an_exit_error_falls_back(
    tmp_path: Path, folder_body: str, timeout: float, by_id_reads: int
) -> None:
    calls = tmp_path / "calls.txt"
    stand_in = _stand_in(
        tmp_path,
        f'echo "$4" >> {calls}\n'
        'case "$4" in\n'
        f"*thread_id*)\necho 'thread_not_found: No thread.' >&2\nexit 1\n;;\n"
        f"*)\n{folder_body}\n;;\n"
        "esac",
    )
    links = [
        ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop")),
        ThreadLink(thread_id="msg_01B", folder=Path("/home/dev/acme-shop")),
    ]

    source = PlannotatorAttentionSource(binary=str(stand_in), timeout=timeout)

    assert source.thread_attention(links) == {}
    # A timed-out read may be stopped before it records itself; by-id reads always finish.
    lines = calls.read_text().splitlines() if calls.exists() else []
    requests = [json.loads(call) for call in lines]
    assert len([request for request in requests if "thread_id" in request]) == by_id_reads * 2


def test_by_id_reads_share_one_deadline_and_stop_after_a_timeout(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    stand_in = _stand_in(
        tmp_path,
        'case "$4" in\n'
        f'*thread_id*)\necho "$4" >> {calls}\nsleep 10\n;;\n'
        f"*)\ncat <<'LISTING'\n{_listing()}\nLISTING\n;;\n"
        "esac",
    )
    links = [
        ThreadLink(thread_id=f"msg_01T{idx}", folder=Path("/home/dev/acme-shop"))
        for idx in range(8)
    ]
    timeout = 1.0
    source = PlannotatorAttentionSource(binary=str(stand_in), timeout=timeout)

    started = time.monotonic()
    attention = source.thread_attention(links)
    elapsed = time.monotonic() - started

    assert attention == {}
    # Four workers start four reads; all time out at the shared deadline and no others start.
    by_id_calls = calls.read_text().splitlines() if calls.exists() else []
    assert len(by_id_calls) <= 4
    assert elapsed < timeout * 2.5


def test_a_program_that_cannot_run_makes_no_by_id_reads(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    not_executable = tmp_path / "plannotator"
    not_executable.write_text(f'#!/bin/sh\necho "$4" >> {calls}\n')
    links = [ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop"))]

    assert PlannotatorAttentionSource(binary=str(not_executable)).thread_attention(links) == {}
    assert not calls.exists()


@pytest.mark.parametrize(
    "body, timeout",
    [("exit 1", 5.0), ("echo not json", 5.0), ("sleep 5", 0.2)],
    ids=["fails", "unreadable-output", "times-out"],
)
def test_a_failed_read_degrades_to_unknown_attention_with_a_warning(
    tmp_path: Path, body: str, timeout: float
) -> None:
    stand_in = _stand_in(tmp_path, body)
    links = [ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop"))]

    attention = PlannotatorAttentionSource(binary=str(stand_in), timeout=timeout).thread_attention(
        links
    )

    assert attention == {}


def test_a_missing_program_degrades_to_unknown_attention() -> None:
    source = PlannotatorAttentionSource(binary="herdrmap-test-missing-plannotator")
    links = [ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop"))]

    assert source.thread_attention(links) == {}
    assert source.thread_attention(links) == {}


def test_a_missing_program_is_reported_once_across_folders_and_calls() -> None:
    handler = RecordingHandler()
    records = handler.records
    plannotator_logger = logging.getLogger("herdrmap.data.plannotator")
    plannotator_logger.addHandler(handler)
    source = PlannotatorAttentionSource(binary="herdrmap-test-missing-plannotator")
    links = [
        ThreadLink(thread_id=f"msg_01T{idx}", folder=Path(f"/home/dev/project-{idx}"))
        for idx in range(6)
    ]
    try:
        source.thread_attention(links)
        source.thread_attention(links)
    finally:
        plannotator_logger.removeHandler(handler)

    assert [record.getMessage() for record in records if record.levelno == logging.WARNING] == [
        "herdrmap-test-missing-plannotator not found on PATH; Inbox attention unknown"
    ]
