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
- Logging to stderr (`HERDMAP_LOG_LEVEL`, WARNING by default) and to
  `~/.herdmap/logs/herdmap.log` (rotated at about 1 MB, three backups; silently off when it
  cannot be written).
