# 0001: Five layers and one terminal-host seam

Status: accepted

## Context

herdrmap reads one terminal host today (hc, herdr-core) and is expected to read another later
(Rex, which has no parent links of its own). If host details leak into the map rules or the
CLI, the second host means edits everywhere. herdrmap also follows the layering of the pan
project, where it started as a prototype.

## Decision

`src/herdrmap` is split into five packages. Imports may only point down this list:

    frontend -> backend -> data -> utils -> core

| Layer | Modules |
| --- | --- |
| `core` | `models`, `errors`, `seams` (domain vocabulary; no I/O, imports only `core`) |
| `utils` | `config`, `logging`, `text` |
| `data` | `hc`, `hosts`, `git`, `workset`, `plannotator`, `attention` |
| `backend` | `project_map`, `herd_map`, `graph` |
| `frontend` | `app`, `render`, `page` |

Plugins (`src/herdrmap/plugins/`) sit beside the layers, not in them: they may import `core`,
`utils` and `data`, and no layer imports them (decisions/0002-plugins.md). `data` also holds
`settings` (the config file) and `plugins` (the entry point loader).

Enforcement: each layer folder has a `ruff.toml` that extends the root `pyproject.toml` and bans
the layers above it through ruff's banned-api check (`TID251`), so `ruff check` fails on an
upward import. The per-layer configs are excluded from the wheel.

The host seam:

- `core.seams.TerminalHost` is a Protocol with two read-only methods. `list_terminals()`
  returns host-neutral `core.models.Terminal` values: address, optional name, optional place
  (`space` and `tab` as separate fields), folder, machine (None when local), agent, status,
  state, optional parent, the host's labels, the foreground program's command line and
  `view_of` (the session a view tab shows; the adapter decides what a view is). `describe_terminals(addresses)` returns `TerminalDetails`
  (optional title and model) for the terminals the host can describe, leaving out any it
  cannot; the page uses it.
- Adapters live in `data/`, one module per host. Everything host-specific stays there: running
  the host program, parsing its output, splitting its place label, resolving a bare parent on
  another machine, and the natural order terminals come back in (which decides where a parent
  cycle is cut).
- Parent links come through the adapter: it fills `Terminal.parent`. A host without parent
  links (Rex) will fill the same field from a links file herdrmap keeps, so the map builder does
  not change.
- The seam also has three writes, used only by `herdrmap link`, `unlink` and `start`:
  `set_links(address, parent, thread, *, parent_name)` (a `None` parent or thread leaves that
  link as it is, so `link --thread` alone records only the thread), `clear_links(address)` and
  `start(name, parent, cwd, argv, thread, *, parent_name, outlive_parent) -> address`. The
  backend gives `parent_name` only when that name picks the orchestrator out alone on its
  machine; `outlive_parent` (default True) keeps the started terminal running when its
  parent's program ends. The hc adapter keeps links in hc labels
  (`herdrmap.parent`, `herdrmap.parent-name`, `herdrmap.inbox-thread`, marker
  `herdrmap.linked=1`) and reports the linked parent's address exactly as stored as
  `Terminal.linked_parent`, its recorded name as `Terminal.linked_parent_name`, and the
  other live terminals with that name on the orchestrator's machine as
  `Terminal.linked_parent_candidates` (the adapter matches names; the backend, which knows
  what an agent session is, picks the one live agent session among them) beside hc's own
  `Terminal.parent`, and the thread as `Terminal.inbox_thread`. It reads them from the labels in
  the first line of `hc events --json` (a full snapshot), with the marker listing and `hc get`
  only as the fallback when that line cannot be read. The backend
  (`project_map.effective_parent`) lets the link win (the person's decision) while it names a
  live agent session, and falls back to the host's parent for a stale link (and then to the
  workset's `Parent:` name, and projects are grouped by folder: see
  decisions/0005-folder-projects.md). A Rex adapter implements the same three methods with its
  own links file keyed by block id; nothing above `data/` changes.
- `data/hosts.HOSTS` is the one registry and the only place that names hosts. The CLI's global
  `--host` option (or `HERDRMAP_HOST`) picks an entry; the default is `hc`.

The attention seam (added with the page view):

- `core.seams.AttentionSource` is a Protocol with one read-only method,
  `thread_attention(links)`: given `ThreadLink`s (a thread id and the local folder whose
  workset named it), it returns `Attention` (open questions, actions) by thread id. A thread
  it cannot read is left out (unknown attention); it never raises.
- The Plannotator adapter lives in `data/plannotator.py`. It reads one listing per folder and
  then, by thread id, each linked thread no listing had (a thread of another Inbox project),
  counting the by-id read's open questions as the listing counts them.
  `data/attention.ATTENTION_SOURCES` is its one registry (`--attention` or `HERDRMAP_ATTENTION`; default `plannotator`, plus
  `none`). Nothing outside `data/` names Plannotator.
- Thread links come from `herdrmap link` (`Terminal.inbox_thread`, any session, orchestrators
  included) and else from the session's workset (.sessions first, then a stream's
  docs/streams: "Inbox thread: msg_..."); both fill
  `Session.inbox_thread`.

Outputs are typed: the backend returns `HerdMap`, `ShownProject`, `ShownSession` or
`SessionGraph` models and
raises typed errors (`HostError`, `SelectorNotFoundError`, `AmbiguousSelectorError`). The
frontend only renders them and maps errors to exit codes.

Lint rules follow pan's set (its decisions/0003-lint-rules.md), including the preview rule
`PLC2701`, with ruff pinned to a minor version. Private names are private to their module:
`tests/unit/test_private_names.py` fails on cross-module use inside `herdrmap`.

## Options considered

- A flat package. Nothing stops host details from spreading; rejected.
- A package per layer in a uv workspace. Real boundaries, but a build per layer for a tool that
  ships as one; rejected.
- Layer subpackages with ruff-enforced import direction and one host seam. Chosen.

## Consequences

- Adding a host, or an attention source, is one module in `data/` plus one registry entry.
- An upward import fails `ruff check` with a message pointing here.
- Moving a module across layers is a change to this record or a new one.
