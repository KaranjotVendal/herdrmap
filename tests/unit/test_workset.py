from __future__ import annotations

from pathlib import Path

import pytest

from herdrmap.core.models import Workset
from herdrmap.data.workset import (
    goal_from_text,
    inbox_thread_from_text,
    parent_name_from_text,
    read_workset,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "# Stream: exports\n\n## Goal\nShip the checkout flow.\n\n## Current task\nTests\n",
            "Ship the checkout flow.",
        ),
        ("## goal\n\n\n  Ship the   checkout flow.  \n", "Ship the checkout flow."),
        ("Goal: ship the checkout flow\nmore\n", "ship the checkout flow"),
        ("GOALS:\nShip the checkout flow.\n", "Ship the checkout flow."),
        ("# Exports\n\n## Current task\nTests\n", None),
        ("Goal-setting notes\nnot a goal heading\n", None),
        ("## Goal\n\n## Current task\nTests\n", None),
        ("## Goal\n", None),
        ("**Goal:** ship the checkout flow\n", "ship the checkout flow"),
        ("- Goal: ship the checkout flow\n", "ship the checkout flow"),
        ("## Goal (v2)\nShip the checkout flow.\n", "Ship the checkout flow."),
        ("__Goal__\n- **Ship the checkout flow.**\n", "Ship the checkout flow."),
        ("* Goal: _ship the checkout flow_\n", "ship the checkout flow"),
        ("1. Goal:\n2. Ship the checkout flow.\n", "Ship the checkout flow."),
        ("## Goals\n### Must\n- Ship the checkout flow.\n", "Ship the checkout flow."),
        ("## Goal\n### Must\n\n#### First\nShip the checkout flow.\n", "Ship the checkout flow."),
        ("## Goal\n### Must\n## Current task\nTests\n", None),
        ("Goal:\n### Must\nShip the checkout flow.\n", None),
    ],
    ids=[
        "heading",
        "lowercase-heading-spaces-collapsed",
        "inline",
        "plural-with-colon",
        "no-goal-line",
        "prose-starting-with-the-word",
        "heading-then-another-heading",
        "heading-at-the-end",
        "bold-label",
        "list-item",
        "heading-with-a-note",
        "goal-line-bullet-and-emphasis-stripped",
        "starred-bullet-italic-goal",
        "numbered-list",
        "deeper-subheading-skipped",
        "several-deeper-subheadings-skipped",
        "subheading-then-same-level-heading",
        "heading-after-a-plain-goal-line",
    ],
)
def test_goal_from_text(text: str, expected: str | None) -> None:
    assert goal_from_text(text) == expected


def test_a_long_goal_is_cut_to_one_short_line() -> None:
    goal = goal_from_text("## Goal\n" + "word " * 60)

    assert goal is not None
    assert len(goal) == 120
    assert goal.endswith("...")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Inbox thread: msg_01ABC\n", "msg_01ABC"),
        (
            'Inbox thread: msg_01ABC (thread name "checkout", project ~/dev/acme-shop)\n',
            "msg_01ABC",
        ),
        ("# Stream\n\n- Inbox thread: msg_01ABC\n", "msg_01ABC"),
        ("**Inbox thread:** msg_01ABC\n", "msg_01ABC"),
        ("inbox thread: `msg_01ABC`\n", "msg_01ABC"),
        ("Inbox thread: msg_01FIRST\nInbox thread: msg_01SECOND\n", "msg_01FIRST"),
        ("Inbox thread: none yet\n", None),
        ("See the Inbox thread: msg_01ABC for details\n", "msg_01ABC"),
        ("- Inbox thread owned: msg_01ABC (name checkout)\n", "msg_01ABC"),
        ("**Inbox thread:** `msg_01ABC`\n", "msg_01ABC"),
        ("INBOX THREAD msg_01ABC\n", "msg_01ABC"),
        ("Inbox thread: msg_01FIRST, replies to msg_01SECOND\n", "msg_01FIRST"),
        ("Inbox thread: pending\nInbox thread: msg_01LATER\n", "msg_01LATER"),
        ("Reply to msg_01ABC when done\n", None),
        ("Inbox thread: xmsg_01ABC\n", None),
        (
            "Goal: answer in the Inbox thread msg_01OTHER\n\n- Inbox thread owned: msg_01MINE\n",
            "msg_01MINE",
        ),
        ("Goal: answer in the Inbox thread msg_01OTHER\n", "msg_01OTHER"),
        ("__Inbox thread__: msg_01ABC\n", "msg_01ABC"),
        ("## Goal\nShip the checkout flow.\n", None),
        ("## Inbox thread: msg_01ABC\n", "msg_01ABC"),
        ("1. Inbox thread: msg_01ABC\n", "msg_01ABC"),
        ("  + Inbox thread: msg_01ABC\n", "msg_01ABC"),
        ("Inbox thread: msg_01AB_CD-rest\n", "msg_01AB_CD"),
    ],
    ids=[
        "plain",
        "with-thread-name",
        "list-item",
        "bold-label",
        "lowercase-backticks",
        "first-line-wins",
        "no-id",
        "mid-sentence",
        "owned-with-a-note",
        "bold-label-backticked-id",
        "uppercase-without-a-colon",
        "first-id-on-the-line-wins",
        "first-line-with-an-id-wins",
        "id-without-the-mention",
        "id-inside-a-longer-word",
        "a-label-line-beats-an-earlier-mention",
        "a-mention-counts-without-a-label-line",
        "underscored-label",
        "absent",
        "heading",
        "numbered-item",
        "indented-plus-item",
        "underscore-in-id",
    ],
)
def test_inbox_thread_from_text(text: str, expected: str | None) -> None:
    assert inbox_thread_from_text(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Parent: acme-shop-orchestrator\n", "acme-shop-orchestrator"),
        ("parent:acme-shop-orchestrator\n", "acme-shop-orchestrator"),
        ("- **Parent:** `acme-shop-orchestrator`\n", "acme-shop-orchestrator"),
        ("## Parent: acme-shop-orchestrator\n", "acme-shop-orchestrator"),
        ("Parent: the lead session\nParent: acme-shop-orchestrator\n", "acme-shop-orchestrator"),
        ("Parent:\nacme-shop-orchestrator\n", None),
        ("Parent: the lead session\n", None),
        ("Parent session started me\n", None),
        ("Grandparent: acme-shop-orchestrator\n", None),
        ("Goal: ship it\n", None),
        ("Parent: acme-shop-orchestrator.\n", "acme-shop-orchestrator"),
        ("Parent: `acme-shop-orchestrator`,\n", "acme-shop-orchestrator"),
        ("Parent: acme/checkout_v2.1\n", "acme/checkout_v2.1"),
        ("Parent: none\n", None),
        ("Parent: None.\n", None),
        ("Parent: N/A\n", None),
        ("Parent: na\n", None),
        ("Parent: -\n", None),
        ("Parent: \u2014\n", None),
        ("Parent: (none)\n", None),
        ("Parent: NULL\n", None),
        ("Parent: TBD\n", None),
        ("Parent: .hidden\n", None),
        ("Parent: acme-shop/\n", None),
        ("Parent: acme@shop\n", None),
        ("Parent: none\nParent: acme-shop-orchestrator\n", "acme-shop-orchestrator"),
    ],
    ids=[
        "plain",
        "lowercase-no-space",
        "bold-list-item-backticks",
        "heading",
        "first-plausible-line-wins",
        "empty-value",
        "value-with-spaces",
        "no-colon",
        "another-label",
        "absent",
        "trailing-period",
        "backticks-then-comma",
        "dots-slashes-underscores",
        "none",
        "none-with-period",
        "n-slash-a",
        "na",
        "dash",
        "em-dash",
        "parenthesised-none",
        "null",
        "tbd",
        "leading-dot",
        "trailing-slash",
        "character-a-name-lacks",
        "placeholder-then-a-name",
    ],
)
def test_parent_name_from_text(text: str, expected: str | None) -> None:
    assert parent_name_from_text(text) == expected


@pytest.mark.parametrize(
    "content, expected",
    [
        (
            "## Goal\nShip the checkout flow.\n\nInbox thread: msg_01ABC\n",
            Workset(goal="Ship the checkout flow.", inbox_thread="msg_01ABC"),
        ),
        (
            "Session: stream-checkout\nParent: acme-shop-orchestrator\n"
            "Goal: Ship the checkout page.\nInbox thread: msg_01ABC\n",
            Workset(
                goal="Ship the checkout page.",
                inbox_thread="msg_01ABC",
                parent_name="acme-shop-orchestrator",
            ),
        ),
        ("## Notes\nnothing here\n", Workset()),
        (None, None),
    ],
    ids=["goal-and-thread", "sessions-workset", "neither", "absent"],
)
def test_read_workset(tmp_path: Path, content: str | None, expected: Workset | None) -> None:
    workset = tmp_path / "workset.md"
    if content is not None:
        workset.write_text(content)

    assert read_workset(workset) == expected


def test_a_path_with_a_nul_byte_reads_as_no_workset(tmp_path: Path) -> None:
    assert read_workset(tmp_path / ".sessions" / "acme\x00shop" / "workset.md") is None
