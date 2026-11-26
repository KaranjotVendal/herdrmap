from __future__ import annotations

from pathlib import Path

import pytest

from herdmap.data.workset import goal_from_text, read_workset_goal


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
    "content, expected",
    [
        ("## Goal\nShip the checkout flow.\n", "Ship the checkout flow."),
        ("## Notes\nnothing here\n", None),
        (None, None),
    ],
    ids=["present", "no-goal-line", "absent"],
)
def test_read_workset_goal(tmp_path: Path, content: str | None, expected: str | None) -> None:
    workset = tmp_path / "workset.md"
    if content is not None:
        workset.write_text(content)

    assert read_workset_goal(workset) == expected
