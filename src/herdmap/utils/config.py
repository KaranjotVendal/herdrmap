from __future__ import annotations

# Coding agents a host names as a terminal's program; they count as agent sessions even
# before they report a status (backend.project_map.is_agent_session).
KNOWN_AGENT_NAMES: frozenset[str] = frozenset({"claude-code", "claude", "pi"})

# The environment variable that picks the terminal host when --host is not given.
HOST_ENV = "HERDMAP_HOST"
# How long a host may take to list its terminals before herdmap gives up.
HOST_LIST_TIMEOUT_SECONDS = 10.0

GIT_BINARY = "git"
GIT_BRANCH_READ_TIMEOUT_SECONDS = 3.0

# A stream's workset file, relative to its project root's folder (or its own folder); the
# stream is its terminal name without STREAM_NAME_PREFIX.
WORKSET_RELATIVE_PATH = "docs/streams/{stream}/workset.md"
STREAM_NAME_PREFIX = "stream-"
WORKSET_GOAL_MAX_LENGTH = 120
