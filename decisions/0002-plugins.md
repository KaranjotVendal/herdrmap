# 0002: Plugins through entry points; worktrees is the first

Status: accepted

## Context

The person wants herdrmap to show which session works in which git worktree and to tidy
worktrees safely. That is useful, but it is not session mapping: it reads and changes git
repositories, and a later idea will want something else again. Putting each into herdrmap's
core would grow every layer with features that not everyone wants.

## Decision

- A plugin is any object matching `core.seams.Plugin`: a `name`, `contribute(terminals)`
  returning a typed `PluginContribution` (JSON-ready `extras` and `badges` by session
  address), and `command_group()` returning a Typer app or None.
- Plugins are found through the Python entry point group `herdrmap.plugins`. Each entry point
  names a factory called with the user's `Settings`. The worktree plugin ships in this
  repository but is declared under the same group in `pyproject.toml`, so it loads exactly
  like an outside plugin.
- `data/settings` reads the optional config file (`~/.config/herdrmap/config.json`,
  `HERDRMAP_CONFIG`): `plugins` (enabled names; all installed ones when absent) and
  `worktree_roots`. `data/plugins.load_plugins` is the only code that reads entry points.
- Contributions: the backend asks each plugin once per map (with every terminal) and puts its
  extras under `Session.extras[<plugin name>]` and its badges on `Card.badges`. The JSON keeps
  `"version": 1`; `extras` is additive. The frontend mounts each command group as
  `herdrmap <plugin name>` (a name that clashes with a built-in command is skipped). Commands
  find the chosen host through `core.seams.CommandContext`.
- Isolation: a plugin that fails to load, to build its commands, or to contribute, or that
  repeats an earlier plugin's name, is skipped with a warning; map, show and page go on. `core`, `utils`, `data`, `backend` and
  `frontend` never import `herdrmap.plugins`; a plugin may import `core`, `utils` and `data`
  only. Both rules are ruff `TID251` bans in the layers' `ruff.toml` files, and the
  private-names test covers plugin modules too.
- Exit codes are shared through `core.exit_codes.ExitCode`, so plugin commands use the same
  numbers (the worktree plugin adds 7 to 11).
- A plugin that reads a lot should cache its contribution briefly: the page asks every 5
  seconds. The worktree plugin reuses its reads for 10 seconds while the set of worktrees
  holding sessions is unchanged.

## Why worktrees is a plugin

It is the person's choice (herdrmap stays a session mapper), and it exercises every part of
the interface: session extras, page badges and commands. It is also the only part of herdrmap
that changes anything on disk, so keeping it in its own package keeps those writes
(`git worktree remove`, `git branch -d`) away from the read-only core.

## Options considered

- Build worktrees into herdrmap's layers. Simplest now, but every later feature would do the
  same; rejected.
- A plugin folder herdrmap scans for modules. No packaging step, but ad hoc imports bypass
  dependency management and versioning; rejected.
- Entry points. The standard Python mechanism, works for plugins in this repository and in
  other packages alike, and needs no code in herdrmap per plugin; chosen.

## Consequences

- Adding a plugin needs no change to herdrmap: a package with an entry point.
- The map, show and page outputs gain `extras` and `badges`, which are empty without plugins.
- After changing entry points, the environment must be re-synced (`uv sync`, or
  `uv tool install --editable . --reinstall`) for them to register.
