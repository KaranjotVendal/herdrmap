# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `herdmap map [--json] [--all]`: projects (an orchestrator and its streams), standalone agent
  sessions, and with `--all` the other terminals; JSON at version 1.
- `herdmap show <selector> [--json]`: one project by label, or one session by address or exact
  name. Exit codes: 3 host failure, 4 not found, 5 ambiguous (a project label shared by several
  projects, or an exact name shared by several sessions); 1 and 2 stay Python's and Typer's.
- Global `--host` option (and `HERDMAP_HOST`) choosing the terminal host; `hc` is the only one,
  read with `hc ls --all --json` so finished terminals show in `map --all` and `show`.
- Branch per local folder (git, 3 second limit) and workset goals for streams.
- `herdmap page [--port N] [--once] [--attention NAME]`: a local page (127.0.0.1 only) that
  draws the session graph as HEAD and THREAD cards with one status each (Needs you, Building,
  Waiting n/m, Idle, Done), "unblocks N", solid and dashed edges, standalone sessions behind a
  toggle, and refreshes from `/graph.json` every 5 seconds. `--once` prints the page as one
  self-contained HTML file. Exit code 6 when the port cannot be used.
- Workset `Inbox thread: msg_...` links; session JSON gains `inbox_thread` and `inbox_folder`.
- Inbox attention from Plannotator (`plannotator inbox call read_thread`, read only), behind a
  new `AttentionSource` seam with its own registry (`--attention`, `HERDMAP_ATTENTION`).
- `TerminalHost.describe_terminals`: session titles and models (hc: `hc get <address> --json`).
- Logging to stderr (`HERDMAP_LOG_LEVEL`, WARNING by default) and to
  `~/.herdmap/logs/herdmap.log` (rotated at about 1 MB, three backups; silently off when it
  cannot be written).
