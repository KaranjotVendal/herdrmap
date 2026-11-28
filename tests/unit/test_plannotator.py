from __future__ import annotations

import json
import logging
import stat
from pathlib import Path

import pytest
from herdrmap_fakes import RecordingHandler

from herdrmap.core.models import Attention, ThreadLink
from herdrmap.data.plannotator import PlannotatorAttentionSource, attention_from_listing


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
            _listing(_thread("msg_01A", 2, 0), _thread("msg_01B", 0, 1)),
            {
                "msg_01A": Attention(open_questions=2, actions=0),
                "msg_01B": Attention(open_questions=0, actions=1),
            },
        ),
        (_listing(_thread("msg_01A", "2", 0), {"thread_id": "msg_01B"}, "junk"), {}),
        (_listing(), {}),
        (json.dumps({"error": "no project"}), None),
        ("not json", None),
    ],
    ids=["counts", "unreadable-threads-skipped", "no-threads", "no-threads-key", "invalid-json"],
)
def test_attention_from_listing(listing: str, expected: dict[str, Attention] | None) -> None:
    assert attention_from_listing(listing) == expected


def _stand_in(folder: Path, body: str) -> Path:
    script = folder / "plannotator"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_one_read_per_project_folder_returns_only_the_linked_threads(tmp_path: Path) -> None:
    calls = tmp_path / "calls.txt"
    listing = _listing(_thread("msg_01A", 1, 0), _thread("msg_01OTHER", 3, 3))
    stand_in = _stand_in(
        tmp_path,
        f'echo "$*" >> {calls}\n'
        '[ "$1 $2 $3" = "inbox call read_thread" ] || exit 9\n'
        f"cat <<'LISTING'\n{listing}\nLISTING",
    )
    links = [
        ThreadLink(thread_id="msg_01A", folder=Path("/home/dev/acme-shop")),
        ThreadLink(thread_id="msg_01B", folder=Path("/home/dev/acme-shop")),
    ]

    attention = PlannotatorAttentionSource(binary=str(stand_in)).thread_attention(links)

    assert attention == {"msg_01A": Attention(open_questions=1, actions=0)}
    [call] = calls.read_text().splitlines()
    assert json.loads(call.removeprefix("inbox call read_thread ")) == {
        "asked_by": "anyone",
        "project_path": "/home/dev/acme-shop",
    }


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
