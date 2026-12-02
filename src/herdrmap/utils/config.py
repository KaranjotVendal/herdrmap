from __future__ import annotations

# Coding agents a host names as a terminal's program; they count as agent sessions even
# before they report a status (backend.project_map.is_agent_session). The same names, as the
# basename of a foreground command line's program, make a terminal an agent session too.
KNOWN_AGENT_NAMES: frozenset[str] = frozenset({"claude-code", "claude", "pi"})
# Programs that run an agent's script: for these the script (the first argument that is not an
# option) is what is matched, by its basename or by one of KNOWN_AGENT_ENTRY_POINTS.
AGENT_INTERPRETERS: frozenset[str] = frozenset({"node", "bun"})
# The end of an agent's script path (as an interpreter's argument), with the agent it runs.
KNOWN_AGENT_ENTRY_POINTS: dict[str, str] = {
    "/claude-code/cli.js": "claude",
    "/claude-code/cli.mjs": "claude",
    "/pi-coding-agent/dist/cli.js": "pi",
}

# The environment variable that picks the terminal host when --host is not given.
HOST_ENV = "HERDRMAP_HOST"
# How long a host may take to list its terminals before herdrmap gives up.
HOST_LIST_TIMEOUT_SECONDS = 10.0
# How long a host may take to print its one-line snapshot of every terminal before herdrmap
# stops it and falls back to the plain listing.
HOST_SNAPSHOT_TIMEOUT_SECONDS = 5.0

GIT_BINARY = "git"
GIT_BRANCH_READ_TIMEOUT_SECONDS = 3.0
GIT_FOLDER_CHECK_TIMEOUT_SECONDS = 3.0
# How many session folders have their git facts (branch, folder check) read at once.
GIT_READ_WORKERS = 8

# A session's workset file, relative to the main working folder of the repository its folder
# is in (its own folder outside git); name is its terminal name.
SESSIONS_WORKSET_RELATIVE_PATH = ".sessions/{name}/workset.md"
# A stream's older workset file, relative to its project root's folder (or its own folder); the
# stream is its terminal name without STREAM_NAME_PREFIX.
WORKSET_RELATIVE_PATH = "docs/streams/{stream}/workset.md"
STREAM_NAME_PREFIX = "stream-"
# A folder named "<name>-worktrees" keeps worktrees of the repository in its sibling <name>: a
# session in it (on another machine, or outside git here) counts toward <name>'s project.
WORKTREES_FOLDER_SUFFIX = "-worktrees"
WORKSET_GOAL_MAX_LENGTH = 120

# How long one host call describing a terminal (title, model) may take, and how many run at
# once.
HOST_DESCRIBE_TIMEOUT_SECONDS = 3.0
HOST_DESCRIBE_WORKERS = 8

# The environment variable that picks the attention source when --attention is not given.
ATTENTION_ENV = "HERDRMAP_ATTENTION"
# How long one attention read (per project folder) may take.
ATTENTION_READ_TIMEOUT_SECONDS = 10.0
# How many attention reads (folder listings, then by-id reads) run at once.
ATTENTION_READ_WORKERS = 8
# After an attention read timed out or its program could not run, how long the source answers
# "unknown" at once instead of calling the program again (the page asks every few seconds).
ATTENTION_BACKOFF_SECONDS = 60.0

# `herdrmap page` serves on this address only, so nothing off this machine can reach it.
PAGE_BIND_ADDRESS = "127.0.0.1"
PAGE_DEFAULT_PORT = 8765
# How often the page re-fetches /graph.json.
PAGE_REFRESH_SECONDS = 5

# The widest a text table column (a session's name, an agent, a branch, a worktree's repo or
# owner) may be, in terminal cells; a longer value is cut with an ellipsis. The last column of a
# table is never padded, so it is not cut.
TEXT_COLUMN_MAX_CELLS = 40

# The user's config file (JSON); HERDRMAP_CONFIG points elsewhere.
CONFIG_ENV = "HERDRMAP_CONFIG"
DEFAULT_CONFIG_RELATIVE_PATH = ".config/herdrmap/config.json"
# Plugins are found through this entry point group.
PLUGIN_ENTRY_POINT_GROUP = "herdrmap.plugins"
