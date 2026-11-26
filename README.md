# herdmap

herdmap maps your coding-agent sessions into projects. A project is one orchestrator session
plus the "stream" sessions it started; everything else is a standalone session. For each
session herdmap shows its address, name, agent, state, git branch and, for a stream, the goal
from its workset file.

It prints a plain-text tree for people, JSON for programs (other tools, orchestrators,
agents), and a local page that draws the session graph. It only reads: it never starts, stops
or messages a session.

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```
git clone <this repository> herdmap
cd herdmap
uv tool install --editable .
```

This puts `herdmap` on your PATH. Installing straight from the git URL
(`uv tool install git+<url>`) will work once the repository is published.

## Commands

### herdmap map [--json] [--all]

A tree per project (the orchestrator, its streams indented under it, a stream's own streams
indented further), then a `standalone` section with the agent sessions that are in no
project. With `--all`, an `other` section lists the terminals that are not agent sessions
(shells, dev servers, finished terminals).

Columns: address, name (else the space / tab it sits in, else its folder name), agent, state
(the agent's status, or `finished`), branch (`-` when none) and the stream's goal.

```
acme-shop
  t7                acme-lead        claude-code  idle     main
    t48             stream-checkout  claude-code  working  checkout-flow  Ship the one-page checkout.
      build-box/t3  stream-build     claude-code  idle     -

standalone
  t30               docs-site        pi           idle     main
```

### herdmap show <selector> [--json]

Shows one project or one session. The selector is tried, in order, as a session address
(`t48`, `build-box/t3`), a project label (`acme-shop`), then an exact session name
(`stream-checkout`). Every terminal can be found by address or name, non-agent and finished
ones included. A label shared by several projects, or a name shared by several sessions (a live
one and a finished one, say), is ambiguous: herdmap lists the candidates and exits 5; use an
address instead.

```
$ herdmap show t48
t48  stream-checkout  claude-code  working  checkout-flow  Ship the one-page checkout.
  role: stream
  project: acme-shop
  parent: t7
  folder: /home/dev/acme-shop-checkout
```

### herdmap page [--port N] [--once] [--attention NAME]

Serves the session graph on `http://127.0.0.1:N/` (default port 8765; `--port 0` picks a free
one). The server listens on 127.0.0.1 only and answers only requests addressed to
`127.0.0.1` or `localhost`. The page re-reads the graph every 5 seconds and redraws; Ctrl-C
stops the server. `--once` prints the page as one self-contained HTML file to stdout and exits
(it does not refresh), for tests or for attaching somewhere.

The page draws one tree per project (projects only; a "standalone sessions" toggle in the
header adds the standalone sessions). Each session is a card:

- HEAD when it has live agent children, otherwise THREAD.
- One status pill, the first that applies: **Needs you** (its linked Inbox thread has open
  questions or action items), **Building** (its agent is working), **Waiting n/m** (a HEAD with
  m live agent children, n of them done, n below m), then **Done** (its agent reported done)
  or **Idle** (anything else). A HEAD whose children are all done is not waiting: it shows its
  own Done or Idle.
- A stream's goal and Inbox thread each come from the first workset that has it (under the
  orchestrator's folder, then the stream's own), so they may come from different folders.
- The title: the stream's workset goal, else the title the session's program set, else its
  name, else its address.
- Bottom left: agent and model (the model from `--model` on its command line, when present).
  Bottom right: "unblocks N", the number of WAITING heads above it.
- Lines: a solid line from a parent down to a THREAD child; a dashed arrow from a HEAD child up
  to its parent (a head waiting on a head).
- Needs-you cards have an orange border; building cards a blue one.

A stream links to its Inbox thread through an `Inbox thread: msg_...` line in its workset
(anything after the id, such as `(thread name ...)`, is ignored). Attention is read with
`--attention` (or `HERDMAP_ATTENTION`): `plannotator` (default) runs
`plannotator inbox call read_thread '{"asked_by": "anyone", "project_path": <folder>}'` once
per project folder, where the folder is the one whose workset named the thread; `none` reads
nothing. A failed, slow (10 seconds) or missing read leaves that attention unknown and logs a
warning; the page still draws. Titles and models come from one `hc get <address> --json` per
project session (several at once, 3 seconds each).

`GET /graph.json` returns the graph (a host failure gives HTTP 503 with
`{"version": 1, "error": "..."}`):

```json
{
  "version": 1,
  "projects": [
    {
      "label": "acme-shop",
      "root": "t7",
      "cards": [<card>, ...],
      "edges": [
        {"source": "t7", "target": "t48", "style": "solid"},
        {"source": "t50", "target": "t7", "style": "dashed"}
      ]
    }
  ],
  "standalone": [<card>, ...]
}
```

A card:

```json
{
  "address": "t48",
  "kind": "thread",
  "title": "Ship the one-page checkout.",
  "agent": "claude-code",
  "model": "opus",
  "status": {"kind": "waiting", "done_children": 1, "live_children": 2},
  "unblocks": 1,
  "project": "acme-shop",
  "parent": "t7",
  "depth": 1,
  "inbox_thread": "msg_01EXAMPLE",
  "attention": {"open_questions": 0, "actions": 1}
}
```

`kind` is `head` or `thread`; `status.kind` is `needs_you`, `building`, `waiting`, `idle` or
`done` (the child counts are null unless it is `waiting`); `attention` is null when the
session has no linked thread or its thread could not be read; `project` is null for a
standalone card. Cards are in tree order, each right after its parent.

### Global option: --host

`herdmap --host <name> map` picks the terminal host to read. The default is `hc`; the
environment variable `HERDMAP_HOST` sets it too (the option wins). An unknown name is a usage
error.

## How sessions are placed

- Only agent sessions take part: a terminal whose agent reports a status, or whose program is
  a known agent (`claude-code`, `claude`, `pi`) that has not reported yet. Shells, dev
  servers and the like never join a project.
- A session's parent is the terminal that started it, as the host reports it. A parent that is
  gone, finished or not an agent session counts as no parent.
- An orchestrator has live agent children and no live parent; a stream has a live parent; any
  other agent session is standalone.
- A project's label is the space its orchestrator sits in, else the orchestrator's name, else
  its folder name, else its address.
- A stream's goal is read from `docs/streams/<name without "stream-">/workset.md` under its
  orchestrator's folder, then under the stream's own folder; a folder on another machine is
  never read. So a stream on another machine gets its goal from its orchestrator's folder when
  that orchestrator is on this machine, and has no goal otherwise. The first `Goal` heading or
  line wins (`## Goal`, `## Goal (v2)`, `**Goal:** ...`, `- Goal: ...`); the goal is the first
  content line after it, skipping subheadings deeper than a Goal heading (`## Goals`,
  `### Must`, `- Ship it.` gives "Ship it."), cut to 120 characters.
- The branch is read once per distinct local folder, for live agent sessions only, with a 3
  second limit. Sessions on another machine never get a branch.
- Finished terminals never join a project and never count as a parent; they appear only in
  `other` (with `--all`) and can be found with `show`.

## JSON

Both commands print an object with `"version": 1`. The version changes only when a key is
removed or changes meaning; new keys may appear without a bump.

`herdmap map --json`:

```json
{
  "version": 1,
  "projects": [
    {
      "label": "acme-shop",
      "root": "t7",
      "sessions": [<session>, ...]
    }
  ],
  "standalone": [<session>, ...],
  "other": [<session>, ...]
}
```

`projects[].sessions` lists the orchestrator first, then each stream right after its parent.
`other` is always present and is an empty list unless `--all` was given.

A session:

```json
{
  "address": "t48",
  "name": "stream-checkout",
  "place": {"space": "acme-shop", "tab": "7"},
  "cwd": "/home/dev/acme-shop-checkout",
  "machine": null,
  "agent": "claude-code",
  "status": "working",
  "state": "live",
  "role": "stream",
  "parent": "t7",
  "depth": 1,
  "branch": "checkout-flow",
  "goal": "Ship the one-page checkout.",
  "inbox_thread": "msg_01EXAMPLE",
  "inbox_folder": "/home/dev/acme-shop"
}
```

| Key | Meaning |
| --- | --- |
| `address` | The host's id for the terminal. |
| `name` | Its name, or null. |
| `place` | Where the host shows it (`space`, `tab`, each nullable), or null. |
| `cwd` | The folder it started in. |
| `machine` | null on this machine, else the other machine's name. |
| `agent` | The program the host names, or null. |
| `status` | `idle`, `working`, `blocked`, `done`, `error`, `none` (reports none) or `unknown`. |
| `state` | `live` or `finished`. |
| `role` | `orchestrator`, `stream` or `standalone`. |
| `parent` | The live parent's address, or null. |
| `depth` | 0 for an orchestrator or a session outside a project, 1 for its streams, and so on. |
| `branch` | The checked-out git branch, or null. |
| `goal` | A stream's workset goal, or null. |
| `inbox_thread` | A stream's Inbox thread id from its workset, or null. |
| `inbox_folder` | The folder whose workset named that thread (the thread's project), or null. |

`herdmap show --json` prints either a project or a session:

```json
{"version": 1, "kind": "project", "project": {"label": "acme-shop", "root": "t7", "sessions": [...]}}
{"version": 1, "kind": "session", "session": {<session>}, "project": "acme-shop"}
```

For a session, `project` is the label of its project, or null when it is in none.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success. |
| 1 | Not herdmap's: an unexpected Python error (a bug; please report it). |
| 2 | Not herdmap's: a usage error from Typer, such as an unknown option or `--host`. |
| 3 | The host could not be read: its program is missing, failed, timed out or printed unreadable output. |
| 4 | `show`: nothing matches the selector. |
| 5 | `show`: the selector is the label of more than one project or the exact name of more than one session (the candidates are listed on stderr). |
| 6 | `page`: the port cannot be used (taken, or not allowed). |

Errors go to stderr as one line; stdout stays empty.

## Hosts

herdmap reads terminals through one small seam, `TerminalHost` (in `src/herdmap/core/seams.py`).

- `hc` (herdr-core): the only host today. herdmap runs `hc ls --all --json` (`--all` so
  finished terminals are listed too) and, for the page, `hc get <address> --json`; nothing
  else.
- Rex: planned, behind the same seam. It will be one more adapter; nothing else changes.

### Adding a host

1. Write `src/herdmap/data/<host>.py` with a class whose `list_terminals()` returns
   `core.models.Terminal` values in the host's natural order, and whose
   `describe_terminals(addresses)` returns a title and model per terminal it can describe
   (an empty dict is fine). The adapter owns everything
   host-specific: parsing its output, splitting its place label into `space` and `tab`,
   setting `machine`, and resolving each `parent` to a full address (or filling it from a
   links file when the host has no parent links). Raise `HostError` when the host cannot be
   read.
2. Add one entry to `HOSTS` in `src/herdmap/data/hosts.py`.
3. Add adapter tests under `tests/unit/` that feed it made-up output.

An attention source (what a linked thread asks of the person) works the same way: implement
`core.seams.AttentionSource` in a `data/` module and add one entry to `ATTENTION_SOURCES` in
`src/herdmap/data/attention.py`.

## Logging

Warnings and errors go to stderr; set `HERDMAP_LOG_LEVEL` (for example `DEBUG` or `INFO`)
to see more. Everything, down to DEBUG, is appended to `~/.herdmap/logs/herdmap.log`; the
folder is created on the first record. The file rotates at about 1 MB and keeps three older
copies (`herdmap.log.1` to `herdmap.log.3`). If the file cannot be written (a read-only home,
a sandbox), file logging turns itself off for that run without any message.

## Development

```
uv sync
uv run ruff check
uv run ruff format --check
uv run ty check
uv run pytest -q
```

See AGENTS.md for the repository layout and rules, and decisions/ for the design records.

## License

MIT. See LICENSE.
