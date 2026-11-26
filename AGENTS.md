# AGENTS.md

herdmap is a read-only CLI that maps coding-agent sessions into projects. Read README.md for
what it does and decisions/ for why it is built this way.

## Repository map

Layers under `src/herdmap/`; imports point down only (decisions/0001-layers.md):

    frontend -> backend -> data -> utils -> core

| Layer | Modules | Holds |
| --- | --- | --- |
| `core` | `models`, `errors`, `seams` | Host-neutral pydantic models (Terminal, Place, Session, Project, HerdMap, show results), errors, the `TerminalHost` and `BranchReader` protocols. No I/O. |
| `utils` | `config`, `logging` | Constants and `initialise_logger`. |
| `data` | `hc`, `hosts`, `git`, `workset` | The hc adapter, the host registry, the git branch read, the workset goal reader. |
| `backend` | `project_map`, `herd_map` | Roles and project labels; building the map and resolving `show` selectors. |
| `frontend` | `app`, `render` | The Typer CLI (parses arguments, maps results and errors to exit codes) and the text rendering. |

Tests live in `tests/unit/`; `herdmap_fakes.py` has the fake host and branch reader. CLI tests
build the app with `create_app(hosts=..., ...)` and pick the fake with `--host`.

## Rules

- Each layer folder has a `ruff.toml` banning imports from the layers above it. Moving a module
  across layers is a decision record.
- Only `data/` knows a host: no host names, host field names or host imports in `core`,
  `backend` or `frontend`. `data/hosts.py` is the one place that names hosts.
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
- herdmap only reads. Never run a command that changes a host's sessions while developing.

## Adding a host

One new module in `data/` that implements `core.seams.TerminalHost` (parsing, `place`,
`machine`, parent resolution or a links file all stay inside it), one entry in
`data/hosts.HOSTS`, and adapter tests with made-up output. Nothing in `core`, `backend` or
`frontend` changes. See README.md, "Adding a host".

## Gates

All four must pass before a change is staged:

    uv run ruff check
    uv run ruff format --check
    uv run ty check
    uv run pytest -q
