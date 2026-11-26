# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `herdrmap link <session> --to <orchestrator> [--thread msg_...]`, `herdrmap unlink <session>`
  and `herdrmap start <name> --under <orchestrator> [--cwd DIR] [--thread msg_...] -- <command>`.
  Links are hc labels (`herdrmap.parent`, `herdrmap.inbox-thread`, marker `herdrmap.linked=1`)
  and win over hc's own parent while the linked orchestrator is a live agent session (a stale
  link falls back); a linked thread comes before the workset line. Re-linking without
  `--thread` keeps the stored thread; unlink refuses when hc's parent would close a cycle. Exit codes:
  12 host write failed, 13 refused (cycle, or not a live agent session).
- `TerminalHost` gains `set_links`, `clear_links` and `start` (hc: `hc label`, `hc run --bg`).

- `herdrmap map [--json] [--all]`: projects (an orchestrator and its streams), standalone agent
  sessions, and with `--all` the other terminals; JSON at version 1.
- `herdrmap show <selector> [--json]`: one project by label, or one session by address or exact
  name. Exit codes: 3 host failure, 4 not found, 5 ambiguous (a project label shared by several
  projects, or an exact name shared by several sessions); 1 and 2 stay Python's and Typer's.
- Global `--host` option (and `HERDRMAP_HOST`) choosing the terminal host; `hc` is the only one,
  read with `hc ls --all --json` so finished terminals show in `map --all` and `show`.
- Branch per local folder (git, 3 second limit) and workset goals for streams.
- `herdrmap page [--port N] [--once] [--attention NAME]`: a local page (127.0.0.1 only) that
  draws the session graph as HEAD and THREAD cards with one status each (Needs you, Building,
  Waiting n/m, Idle, Done), "unblocks N", solid and dashed edges, standalone sessions behind a
  toggle, and refreshes from `/graph.json` every 5 seconds. `--once` prints the page as one
  self-contained HTML file. Exit code 6 when the port cannot be used.
- Workset `Inbox thread: msg_...` links; session JSON gains `inbox_thread` and `inbox_folder`.
- Inbox attention from Plannotator (`plannotator inbox call read_thread`, read only), behind a
  new `AttentionSource` seam with its own registry (`--attention`, `HERDRMAP_ATTENTION`).
- `TerminalHost.describe_terminals`: session titles and models (hc: `hc get <address> --json`).
- Plugins: found through the `herdrmap.plugins` entry point group, enabled in
  `~/.config/herdrmap/config.json` (`HERDRMAP_CONFIG`). A plugin adds session `extras` (in the
  map and show JSON, keyed by plugin name; additive, still version 1), card badges and its own
  commands. A broken plugin is skipped with a warning.
- The `worktree` plugin: `herdrmap worktree ls [--orphans] [--size] [--check-prs] [--json]` and
  `herdrmap worktree rm <path> [--force] [--yes]` (shows what would be lost, asks y/N, refuses
  unsafe removals with exit 7 and live-session or main-worktree removals with exit 8; exit 9
  declined, 10 git failed, 11 already gone from disk), plus a branch badge on page cards. It
  never deletes the default branch or a branch checked out elsewhere, treats anything git
  cannot read as unknown (never zero, never an orphan, unsafe to remove without `--force`),
  counts a merged pull request only when its head commit holds the tip, and reuses what it
  read for map, show and page for 10 seconds.
- Logging to stderr (`HERDRMAP_LOG_LEVEL`, WARNING by default) and to
  `~/.herdrmap/logs/herdrmap.log` (rotated at about 1 MB, three backups; silently off when it
  cannot be written).
