from __future__ import annotations

# Coding agents a host names as a terminal's program; they count as agent sessions even
# before they report a status (backend.project_map.is_agent_session).
KNOWN_AGENT_NAMES: frozenset[str] = frozenset({"claude-code", "claude", "pi"})

# The environment variable that picks the terminal host when --host is not given.
HOST_ENV = "HERDRMAP_HOST"
# How long a host may take to list its terminals before herdrmap gives up.
HOST_LIST_TIMEOUT_SECONDS = 10.0

GIT_BINARY = "git"
GIT_BRANCH_READ_TIMEOUT_SECONDS = 3.0

# A stream's workset file, relative to its project root's folder (or its own folder); the
# stream is its terminal name without STREAM_NAME_PREFIX.
WORKSET_RELATIVE_PATH = "docs/streams/{stream}/workset.md"
STREAM_NAME_PREFIX = "stream-"
WORKSET_GOAL_MAX_LENGTH = 120

# How long one host call describing a terminal (title, model) may take, and how many run at
# once.
HOST_DESCRIBE_TIMEOUT_SECONDS = 3.0
HOST_DESCRIBE_WORKERS = 8

# The environment variable that picks the attention source when --attention is not given.
ATTENTION_ENV = "HERDRMAP_ATTENTION"
# How long one attention read (per project folder) may take.
ATTENTION_READ_TIMEOUT_SECONDS = 10.0

# `herdrmap page` serves on this address only, so nothing off this machine can reach it.
PAGE_BIND_ADDRESS = "127.0.0.1"
PAGE_DEFAULT_PORT = 8765
# How often the page re-fetches /graph.json.
PAGE_REFRESH_SECONDS = 5

# The user's config file (JSON); HERDRMAP_CONFIG points elsewhere.
CONFIG_ENV = "HERDRMAP_CONFIG"
DEFAULT_CONFIG_RELATIVE_PATH = ".config/herdrmap/config.json"
# Plugins are found through this entry point group.
PLUGIN_ENTRY_POINT_GROUP = "herdrmap.plugins"
