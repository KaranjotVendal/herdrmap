# AGENTS.md

herdrmap is a read-only CLI that maps coding-agent sessions into projects. Read README.md for
what it does and decisions/ for why it is built this way.

## Repository map

Layers under `src/herdrmap/`; imports point down only (decisions/0001-layers.md):

    frontend -> backend -> data -> utils -> core

| Layer | Modules | Holds |
| --- | --- | --- |
| `core` | `models`, `errors`, `seams` | Host-neutral pydantic models (Terminal with its labels, foreground program, view_of, details and marked_orchestrator, Place, Session with attention, needs_you and folder_problem, ProjectFolder, Project, HerdMap with its home bases, show results, the page graph: Card, Edge, SessionGraph), errors, the `TerminalHost`, `BranchReader` (branch and folder check) and `AttentionSource` protocols. No I/O. |
| `utils` | `config`, `logging`, `text` | Constants, `initialise_logger`, and terminal-safe text helpers (`terminal_safe`, display width, column fitting). |
| `data` | `hc`, `hosts`, `git`, `workset`, `plannotator`, `attention`, `settings`, `plugins`, `app_worktrees` | The config file reader, the Herdr app's worktree folder (`app_worktrees`), the plugin loader (the one place that reads entry points), the hc adapter (one `hc events` snapshot line, `hc ls` fallback; view-tab detection) and the host registry, the git branch read, folder check and main-folder lookup, the workset reader (goal, Inbox thread, Parent), the Plannotator attention adapter and the attention-source registry. |
| `backend` | `project_map`, `herd_map`, `graph`, `links` | What counts as an agent session, parents (link, host, workset Parent:), roles (home base included) and folder projects (decisions/0005); building the map (project folders, attention, needs-you, folder problems) and resolving `show` selectors; building the page graph (card kinds, statuses, unblocks, edges). |
| `frontend` | `app`, `link_commands`, `render`, `page`, `page_template.html` | The Typer CLI (parses arguments, maps results and errors to exit codes), the text rendering, the page server (127.0.0.1 only) and the page itself (inline CSS and vanilla JS, nothing remote). |
| `plugins` | `worktrees/` (`models`, `git`, `inventory`, `fetch`, `fetch_record`, `squash`, `commit_facts`, `cache_files`, `verdicts`, `ignored`, `removal`, `prs`, `sizes`, `render`, `cli`, `plugin`) | Plugins that ship with herdrmap. Each loads only through its `herdrmap.plugins` entry point, like an outside plugin. |

Tests live in `tests/unit/`; `herdrmap_fakes.py` has the fake host, branch reader and attention
source. CLI tests build the app with `create_app(hosts=..., attention_sources=..., ...)` and pick
the fake with `--host`. Adapter tests use small stand-in scripts, never the real programs.

## Rules

- Plugins: `core`, `utils`, `data`, `backend` and `frontend` never import `herdrmap.plugins`
  (each layer's `ruff.toml` bans it); plugins load only through `data/plugins.load_plugins`.
  A plugin may import `core`, `utils` and `data`, never `backend` or `frontend`
  (`src/herdrmap/plugins/ruff.toml`). See decisions/0002-plugins.md.
- The worktree plugin writes to real repositories only through `worktree rm` (its narrow
  refresh fetch of that one repository, then the removal) and the narrow fetch of the
  default branch and the trunk in `worktree ls --fetch` (decisions/0003); everything else
  only reads. A plain
  `worktree ls` no longer fetches. `git worktree remove`, `git branch -d` and
  `git update-ref -d` (only for a branch verified as done, or stale and agreed, and only at
  the commit herdrmap checked) run only from `herdrmap worktree rm`. `git fetch` and the
  read-only `git ls-remote --heads` run only from `herdrmap worktree rm` and
  `herdrmap worktree ls --fetch`, and `git push --delete` (a stale branch's remote branch,
  leased on the commit shown) only from `herdrmap worktree rm` after the person said yes to
  that branch, never with `--yes`, never with `--no-verify` (the owner's hooks run;
  decisions/0004); all of them from `fetch.py` or `git.py`. Tests run them only against throwaway
  repositories and bare remotes under pytest's `tmp_path` (`tests/unit/worktree_repos.py`),
  with the developer's git config shut out by `tests/conftest.py`. While developing, never
  run `worktree ls --fetch`, `worktree rm`, or `--check-prs` against a real repository.

- Each layer folder has a `ruff.toml` banning imports from the layers above it. Moving a module
  across layers is a decision record.
- Only `data/` knows a host or an attention source: no host or Plannotator names, field names
  or imports in `core`, `backend` or `frontend`. `data/hosts.py` and `data/attention.py`
  are the only places that name them, and `data/app_worktrees.py` is the one place that knows
  the Herdr app's worktree folder (its settings file, key and default).
- The page escapes nothing by hand: session text reaches it only as embedded JSON (with `<`,
  `>` and `&` escaped) that the script draws with `textContent`. Keep it that way.
- A name with a leading underscore is private to its module; `tests/unit/test_private_names.py`
  enforces it.
- The CLI holds no logic: it parses arguments, calls the backend and maps typed results and
  errors to output and exit codes.
- Style: no module docstrings, descriptive names, `X | None`, built-in generics, f-strings in
  logger calls, pathlib, no emojis. Each module logs through `logger = initialise_logger(__name__)`.
- Tests: parametrize repeated bodies; no tautological or pydantic round-trip tests.
- Public repository: examples, fixtures, tests and docs use made-up names only
  (`acme-shop`, `stream-checkout`, `/home/dev/acme-shop`, machine `build-box`). Never copy
  real session names, paths, hostnames or machine names from a live host.
- herdrmap only reads, except `link`, `unlink` and `start` (`backend/links.py`, through
  `TerminalHost.set_links`, `clear_links` and `start`). Tests use the fake host or a stand-in
  hc script; never label, start or stop a real terminal while developing, except a throwaway
  one you started yourself.

## Adding a plugin

A package with a factory `(Settings) -> Plugin` declared under the `herdrmap.plugins` entry
point group; see README.md, "Writing a plugin". In this repository a plugin lives in
`src/herdrmap/plugins/<name>/` and is declared in `pyproject.toml`; run `uv sync` (or reinstall
the tool) after adding the entry point.

## Adding a host or an attention source

One new module in `data/` that implements `core.seams.TerminalHost` (parsing, `place`,
`machine`, parent resolution or a links file all stay inside it), one entry in
`data/hosts.HOSTS`, and adapter tests with made-up output. An attention source is the same
shape: a `data/` module implementing `core.seams.AttentionSource` and one entry in
`data/attention.ATTENTION_SOURCES`. Nothing in `core`, `backend` or
`frontend` changes. See README.md, "Adding a host".

## Gates

All four must pass before a change is staged:

    uv run ruff check
    uv run ruff format --check
    uv run ty check
    uv run pytest -q
