from __future__ import annotations

import json
import logging
import stat
import subprocess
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
from herdrmap.utils.config import ATTENTION_READ_WORKERS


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
        for idx in range(ATTENTION_READ_WORKERS * 2)
    ]
    timeout = 1.0
    source = PlannotatorAttentionSource(binary=str(stand_in), timeout=timeout)

    started = time.monotonic()
    attention = source.thread_attention(links)
    elapsed = time.monotonic() - started

    assert attention == {}
    # Twice as many threads as workers: each worker starts one read, all time out at the shared
    # deadline, and no others start.
    by_id_calls = calls.read_text().splitlines() if calls.exists() else []
    assert len(by_id_calls) <= ATTENTION_READ_WORKERS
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


class _Clock:
    # A clock the test moves by hand.
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _logged_requests(calls: Path) -> list[str]:
    return calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize(
    "body, timeout, backs_off",
    [
        ("sleep 5", 0.2, True),
        ("exit 1", 5.0, False),
        ("echo not json", 5.0, False),
    ],
    ids=["timed-out", "exit-error", "unreadable-output"],
)
def test_only_a_read_that_timed_out_or_could_not_run_starts_a_backoff(
    tmp_path: Path, body: str, timeout: float, *, backs_off: bool
) -> None:
    calls = tmp_path / "calls.txt"
    stand_in = _stand_in(tmp_path, f'echo "$4" >> {calls}\n{body}')
    clock = _Clock()
    source = PlannotatorAttentionSource(binary=str(stand_in), timeout=timeout, clock=clock)
    links = [ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop"))]

    source.thread_attention(links)
    first_calls = len(_logged_requests(calls))
    clock.now += 30
    started = time.monotonic()
    assert source.thread_attention(links) == {}
    elapsed = time.monotonic() - started

    assert len(_logged_requests(calls)) == (first_calls if backs_off else first_calls * 2)
    if backs_off:
        assert elapsed < 0.1


def test_the_backoff_is_logged_at_debug_and_ends_after_its_time(tmp_path: Path) -> None:
    hang = tmp_path / "hang"
    hang.write_text("")
    calls = tmp_path / "calls.txt"
    listing = _listing(_thread("msg_01A", 1, 0))
    stand_in = _stand_in(
        tmp_path,
        f"echo \"$4\" >> {calls}\n[ -e {hang} ] && sleep 5\ncat <<'LISTING'\n{listing}\nLISTING",
    )
    clock = _Clock()
    source = PlannotatorAttentionSource(
        binary=str(stand_in), timeout=0.2, backoff=60.0, clock=clock
    )
    links = [ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop"))]
    handler = RecordingHandler()
    plannotator_logger = logging.getLogger("herdrmap.data.plannotator")
    plannotator_logger.addHandler(handler)
    try:
        assert source.thread_attention(links) == {}
        clock.now += 59
        # A timed-out read may be stopped before it records itself: count from here.
        before_the_skip = len(_logged_requests(calls))
        assert source.thread_attention(links) == {}
        after_the_skip = len(_logged_requests(calls))
        hang.unlink()
        clock.now += 2
        recovered = source.thread_attention(links)
    finally:
        plannotator_logger.removeHandler(handler)

    assert recovered == {"msg_01A": Attention(open_questions=1, actions=0)}
    assert after_the_skip == before_the_skip
    assert len(_logged_requests(calls)) == after_the_skip + 1
    skipped = [record for record in handler.records if "backing off" in record.getMessage()]
    assert [record.levelno for record in skipped] == [logging.DEBUG]
    warnings = [record for record in handler.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_a_by_id_read_that_timed_out_backs_off_that_thread_only(tmp_path: Path) -> None:
    by_id = _by_id("msg_01C", _entry("q-1", "open"))
    stand_in, calls = _routing_stand_in(
        tmp_path,
        _listing(),
        f"case \"$4\" in\n*msg_01B*) sleep 5;;\n*) cat <<'THREAD'\n{by_id}\nTHREAD\n;;\nesac",
    )
    clock = _Clock()
    source = PlannotatorAttentionSource(binary=str(stand_in), timeout=2.0, clock=clock)
    links = [ThreadLink(thread_id="msg_01B", folder=Path("/home/dev/acme-shop"))]
    answered = [ThreadLink(thread_id="msg_01C", folder=Path("/home/dev/acme-shop"))]

    source.thread_attention(links)
    hung_reads = _by_id_reads(calls)
    clock.now += 30
    second = source.thread_attention(links + answered)

    assert second == {"msg_01C": Attention(open_questions=1, actions=0)}
    assert _by_id_reads(calls).count("msg_01B") == hung_reads.count("msg_01B")


def _by_id_reads(calls: Path) -> list[str]:
    return [
        json.loads(call)["thread_id"]
        for call in _logged_requests(calls)
        if "thread_id" in json.loads(call)
    ]


def test_a_hung_folder_backs_off_alone_and_the_others_keep_their_attention(
    tmp_path: Path,
) -> None:
    hung = "/home/dev/acme-hung"
    calls = tmp_path / "calls.txt"
    listings = {
        "/home/dev/acme-shop": _listing(_thread("msg_01SHOP", 2, 0)),
        "/home/dev/acme-blog": _listing(_thread("msg_01BLOG", 1, 1)),
    }
    cases = "".join(
        f"*{folder}*)\ncat <<'LISTING'\n{listing}\nLISTING\n;;\n"
        for folder, listing in listings.items()
    )
    stand_in = _stand_in(
        tmp_path,
        f'echo "$4" >> {calls}\ncase "$4" in\n*{hung}*)\nsleep 5\n;;\n{cases}esac',
    )
    # The first run of a new script can be slow (the OS checks it): run it once beforehand.
    subprocess.run([str(stand_in), "warm", "up", "only", "{}"], check=False, capture_output=True)
    calls.unlink(missing_ok=True)
    timeout = 1.0
    clock = _Clock()
    source = PlannotatorAttentionSource(
        binary=str(stand_in), timeout=timeout, backoff=60.0, clock=clock
    )
    links = [
        ThreadLink(thread_id="msg_01SHOP", folder=Path("/home/dev/acme-shop")),
        ThreadLink(thread_id="msg_01HUNG", folder=Path(hung)),
        ThreadLink(thread_id="msg_01BLOG", folder=Path("/home/dev/acme-blog")),
    ]
    expected = {
        "msg_01SHOP": Attention(open_questions=2, actions=0),
        "msg_01BLOG": Attention(open_questions=0, actions=1),
    }

    def hung_reads() -> int:
        return sum(1 for call in _logged_requests(calls) if hung in call)

    results = []
    hung_counts = []
    for advance in (0, 20, 20, 21):
        clock.now += advance
        started = time.monotonic()
        results.append(source.thread_attention(links))
        hung_counts.append((hung_reads(), time.monotonic() - started))

    assert results == [expected] * 4
    # Run 1 reads the hung folder (it may be stopped before it records itself); runs 2 and 3
    # (20 and 40 seconds on) skip it at once; run 4 (61 seconds on) tries it again.
    first_count = hung_counts[0][0]
    assert [count for count, _ in hung_counts[1:3]] == [first_count, first_count]
    assert all(elapsed < timeout / 2 for _, elapsed in hung_counts[1:3])
    assert hung_counts[3][1] >= timeout
    # No by-id read is made for the hung folder's thread: its folder said nothing.
    assert not any("msg_01HUNG" in call for call in _logged_requests(calls))


def test_a_completed_read_clears_only_a_backoff_set_before_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = tmp_path / "calls.txt"
    stand_in = _stand_in(tmp_path, f'echo "$4" >> {calls}\nexit 1')
    clock = _Clock()
    source = PlannotatorAttentionSource(binary=str(stand_in), backoff=60.0, clock=clock)
    folder = Path("/home/dev/acme-shop")
    links = [ThreadLink(thread_id="msg_01A", folder=folder)]
    original_call = source._call  # noqa: SLF001 - stages two runs racing on one folder

    def call_while_another_run_times_out(
        request: dict[str, object], *, timeout: float
    ) -> subprocess.CompletedProcess[str] | None:
        # This run's read completes only after a run in parallel backed the folder off.
        completed = original_call(request, timeout=timeout)
        source._start_backoff(f"folder:{folder}", f"folder {folder}")  # noqa: SLF001
        return completed

    monkeypatch.setattr(source, "_call", call_while_another_run_times_out)
    source.thread_attention(links)
    monkeypatch.undo()
    clock.now += 30
    source.thread_attention(links)

    folder_reads = [call for call in _logged_requests(calls) if "project_path" in call]
    assert len(folder_reads) == 1
