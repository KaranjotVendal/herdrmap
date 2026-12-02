from __future__ import annotations

import re
from pathlib import Path

from herdrmap.core.models import Workset
from herdrmap.utils.config import WORKSET_GOAL_MAX_LENGTH
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# A Markdown heading's hashes, then a list bullet ("-", "*", "+", "1.", "1)").
_LINE_MARKERS = re.compile(r"^\s*(?:#+\s*)?(?:(?:[-*+]|\d+[.)])\s+)?")
# A Goal line, once its markers are gone: "Goal", "Goals", "**Goal:** ship it", "__Goal__:",
# "Goal (v2)" (any case). The group is the goal when it follows a colon on the same line;
# prose that merely starts with the word ("Goal-setting is ...") is not a Goal line.
_GOAL_LINE = re.compile(
    r"^[*_]*goals?[*_]*(?:\s*\([^)]*\))?[*_]*\s*(?::[*_]*\s*(.*))?$", re.IGNORECASE
)
# A stream's link to its Inbox thread. Best: a line labelled "Inbox thread", once its list and
# heading markers are gone: the label (in bold or not, optionally with a word or two after it,
# as in "Inbox thread owned") then a colon ("Inbox thread: msg_X", "- Inbox thread owned: msg_X
# (...)", "**Inbox thread:** `msg_X`"). Only without such a line: any line that mentions
# "Inbox thread" (any case). Either way the id is the first msg_ id on the line, not part of a
# longer word.
_INBOX_THREAD_LABEL = re.compile(
    r"^[*_]*inbox thread(?:\s+[A-Za-z-]+){0,2}[*_]*\s*:", re.IGNORECASE
)
_INBOX_THREAD_MENTION = re.compile(r"inbox thread", re.IGNORECASE)
# A Parent line, once its markers are gone: "Parent: acme-lead", "**Parent:** `acme-lead`"
# (any case). The group is the text after the colon.
_PARENT_LABEL = re.compile(r"^[*_]*parent[*_]*\s*:[*_]*\s*(.*)$", re.IGNORECASE)
_PARENT_NAME_WRAPPING = "*_`"
# Punctuation that may end a Parent line ("Parent: acme-lead.") and is not part of the name.
_PARENT_NAME_TRAILING = ".,;:"
# A session name: letters, digits, ".", "_", "-" and "/", not starting or ending with "." or
# "/".
_SESSION_NAME = re.compile(r"^[A-Za-z0-9_-](?:[A-Za-z0-9._/-]*[A-Za-z0-9_-])?$")
# Values that say there is no parent (compared in lower case).
_NO_PARENT_PLACEHOLDERS = {"none", "n/a", "na", "-", "\u2014", "(none)", "null", "tbd"}
_THREAD_ID = re.compile(r"(?<![A-Za-z0-9_])(msg_[A-Za-z0-9_]+)")
_HEADING_PREFIX = "#"
_EMPHASIS_CHARACTERS = "*_ "
_ELLIPSIS = "..."


def _without_markers(line: str) -> str:
    return _LINE_MARKERS.sub("", line, count=1).strip()


def _goal_line_text(line: str) -> str | None:
    # The text after a Goal line: "" when the goal follows on a later line, None when the line
    # is not a Goal line.
    match = _GOAL_LINE.match(_without_markers(line))
    if match is None:
        return None
    return (match.group(1) or "").strip()


def _goal_text(line: str) -> str:
    # A goal without the list bullet or emphasis around it ("- **Ship it**" is "Ship it").
    return _without_markers(line).strip(_EMPHASIS_CHARACTERS)


def _shortened(text: str) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= WORKSET_GOAL_MAX_LENGTH:
        return one_line
    return one_line[: WORKSET_GOAL_MAX_LENGTH - len(_ELLIPSIS)].rstrip() + _ELLIPSIS


def _heading_level(line: str) -> int:
    # The number of leading hashes: 0 for a line that is not a Markdown heading.
    stripped = line.lstrip()
    return len(stripped) - len(stripped.lstrip(_HEADING_PREFIX))


def _content_after(lines: list[str], goal_level: int) -> str | None:
    # The first content line under a Goal line, skipping subheadings deeper than a Goal
    # heading ("## Goals", "### Must", "- Ship it."). Any other heading ends the search.
    for line in lines:
        if not line.strip():
            continue
        level = _heading_level(line)
        if level == 0:
            return line
        if goal_level == 0 or level <= goal_level:
            return None
    return None


def goal_from_text(text: str) -> str | None:
    # The first content line after the first Goal line (or the text on the Goal line itself,
    # as in "Goal: ship it"), on one short line. None when there is no Goal line, or when
    # nothing but another heading of the same or a higher level follows it.
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        inline_goal = _goal_line_text(line)
        if inline_goal is None:
            continue
        if inline_goal:
            return _shortened(_goal_text(inline_goal)) or None
        following = _content_after(lines[idx + 1 :], _heading_level(line))
        if following is None:
            return None
        return _shortened(_goal_text(following)) or None
    return None


def _first_thread_id(lines: list[str]) -> str | None:
    for line in lines:
        match = _THREAD_ID.search(line)
        if match is not None:
            return match.group(1)
    return None


def inbox_thread_from_text(text: str) -> str | None:
    # The first msg_ id on the first "Inbox thread" label line that has one; else on the first
    # line that merely mentions "Inbox thread" and has one; None when neither has an id.
    lines = text.splitlines()
    labelled = [line for line in lines if _INBOX_THREAD_LABEL.match(_without_markers(line))]
    mentioning = [line for line in lines if _INBOX_THREAD_MENTION.search(line)]
    return _first_thread_id(labelled) or _first_thread_id(mentioning)


def _plausible_session_name(text: str) -> str | None:
    # The name without emphasis, backticks or trailing punctuation around it; None for a
    # placeholder ("none", "n/a", "tbd", ...) or anything that is not a session name (a
    # sentence, an empty value, characters a session name does not have).
    name = text.strip().strip(_PARENT_NAME_WRAPPING).rstrip(_PARENT_NAME_TRAILING)
    name = name.strip(_PARENT_NAME_WRAPPING)
    if name.lower() in _NO_PARENT_PLACEHOLDERS or _SESSION_NAME.match(name) is None:
        return None
    return name


def parent_name_from_text(text: str) -> str | None:
    # The session name on the first line labelled "Parent:" that names a plausible one.
    for line in text.splitlines():
        match = _PARENT_LABEL.match(_without_markers(line))
        if match is None:
            continue
        name = _plausible_session_name(match.group(1))
        if name is not None:
            return name
    return None


def read_workset(path: Path) -> Workset | None:
    # The goal, Inbox thread and parent name of the workset file at `path`; None when it is
    # missing or unreadable.
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, ValueError:
        # ValueError: text that is not UTF-8 (UnicodeDecodeError), or a path with a NUL byte.
        return None
    workset = Workset(
        goal=goal_from_text(text),
        inbox_thread=inbox_thread_from_text(text),
        parent_name=parent_name_from_text(text),
    )
    logger.debug(
        f"workset read path={path} has_goal={workset.goal is not None} "
        f"has_inbox_thread={workset.inbox_thread is not None} "
        f"has_parent={workset.parent_name is not None}"
    )
    return workset
