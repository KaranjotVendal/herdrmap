# herdrmap

herdrmap maps your coding-agent sessions into projects. A project is the sessions working in
one folder (a repository's main folder, its worktrees included): the orchestrators there and
the "stream" sessions they started. A home base (an orchestrator that started other
orchestrators) stands apart from every project; everything else is a standalone session. For each
session herdrmap shows its address, name, agent, state, git branch and the goal from its
workset file.

It prints a plain-text tree for people, JSON for programs (other tools, orchestrators,
agents), and a local page that draws the session graph. Plugins add to all three; the first,
`worktree`, links sessions to their git worktrees and removes worktrees safely. Apart from `link`,
`unlink` and `start` (which record links and start sessions) and `worktree rm`, it only reads; it
never stops or messages a session.

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```
git clone <this repository> herdrmap
cd herdrmap
uv tool install --editable .
```

This puts `herdrmap` on your PATH. Installing straight from the git URL
(`uv tool install git+<url>`) will work once the repository is published.

## Commands

### herdrmap map [--json] [--all] [--no-extras] [--attention NAME]

A `home bases` section first (when there are any), then a tree per project (each top of
the project's tree, the sessions it started in the same project indented under it, their own
streams indented further), then a `standalone` section with the agent sessions that are in
no project. With `--all`, an `other` section lists the terminals that are not agent sessions
(shells, dev servers, finished terminals, and view tabs as `view of <stream>`).

Columns: address, name (else the space / tab it sits in, else its folder name), agent, state
(the agent's status, or `finished`), branch (`-` when none) and the stream's goal. A session
that needs you says so after its state: `blocked, needs you` or `error, needs you` (its agent
is stuck), `idle, needs you (2 questions)` or `(1 action)` (its Inbox thread asks something).

Text output is safe to print whatever the sessions are called: in `map`, `show` and the
warnings on stderr, every control character in session-supplied text (C0, C1 and DEL: escape
sequences, line breaks, tabs) is written as a visible escape: `\n`, `\r`, `\t`, or `\xNN`
for any other (ESC is `\x1b`). Every format character (Unicode category Cf: bidi controls,
zero-width characters, U+FEFF, the soft hyphen U+00AD), the line and paragraph separators
U+2028 and U+2029, and the tag block U+E0000 to U+E007F are written as `\uXXXX` (or
`\UXXXXXXXX`), so a name cannot reorder or hide text; only the zero-width joiner (U+200D) is
kept, since emoji sequences need it. Columns line up by terminal cells (CJK and other wide
characters take two cells, a character followed by U+FE0F two, an emoji ZWJ sequence two in
all, combining marks none, an escape its length), and the name, agent and branch columns are at
most 40 cells wide, cut with "…" between whole characters (never inside an escape or an emoji
sequence). The last column (goal) is
not cut, and `show` prints its one row uncut. `--json` keeps every string exactly as the host
gave it.

```
home bases
  t1            lead             claude-code  idle                          -

acme-shop
  t7            acme-lead        claude-code  blocked, needs you            -
    t48         stream-checkout  claude-code  working                       checkout-flow  Ship the one-page checkout.

acme-build  under stream-checkout
  build-box/t3  stream-build     claude-code  idle, needs you (1 question)  -

standalone
  t30           docs-site        pi           idle                          main
```

Here `t1` is a home base, `t48` works in a git worktree of acme-shop
(`/home/dev/acme-shop-checkout`) and so counts toward `acme-shop`, and `build-box/t3`, which `t48` started on another
machine, tops its own folder's project (its `parent` is still `t48`).

A project's top session started from another place (not a home base) says who: `under <parent>`
(the parent's name, followed by its address when another session has the same name, else its
address) after the project heading when every top shares that parent, else as `(under <parent>)`
on its own line under that session's row.

`--attention` (or `HERDRMAP_ATTENTION`) picks where Inbox attention comes from, as for the
page: `plannotator` (default) or `none`. It is read once per map (one `read_thread` per
project folder, then one by thread id for each linked thread those listings lack, in
parallel), for the live agent sessions with a linked thread. A failed or
slow read leaves attention unknown with one warning; the map still prints.

`--no-extras` skips plugin contributions for this run: no plugin is asked for its extras or
badges, so every session's `extras` is `{}`. The JSON keeps the same keys and version; plugin
commands (`herdrmap worktree ...`) are unaffected. It is for callers that need only sessions and
projects and want the map fast (the worktree plugin's scan is most of a map's time).

A live agent session on this machine whose folder is gone, or is no longer in a git work tree
(a removed or pruned worktree), gets one
warning line on stderr, for example
`herdrmap: warning: t48 (stream-checkout): folder /home/dev/acme-shop-checkout no longer exists`.
A folder that was never in a repository is fine. "No longer in a work tree" means a `.git` file
whose gitdir target is gone, or git saying "not a git repository" for a folder with a `.git`
at or above it; any other git failure (dubious ownership, a corrupt index) is treated as
unknown and not warned about. Each folder is checked once, only when it has no branch, with
`git --no-optional-locks rev-parse --is-inside-work-tree` (3 seconds), and only by `map` and
`show` (not by the page, `link`, `unlink` or `start`).

### herdrmap show <selector> [--json] [--no-extras] [--attention NAME]

Shows one project or one session. The selector is tried, in order, as a session address
(`t48`, `build-box/t3`), a project folder (`/home/dev/acme-shop`, or
`build-box:/home/dev/acme-shop` for a folder on another machine), a project label
(`acme-shop`, the folder's name), then an exact session name (`stream-checkout`). Home
bases are found by address or name; `project` is absent for them. Every terminal can be
found by address or name, non-agent and finished ones included. A label shared by several
projects (or a bare path shared by folders on several machines), or a name shared by several
sessions (a live one and a finished one, say), is ambiguous: herdrmap lists the candidates
(a project with its root and folder) and exits 5; use an address or a folder instead.

```
$ herdrmap show t48
t48  stream-checkout  claude-code  idle, needs you (1 question)  checkout-flow  Ship the one-page checkout.
  role: stream
  project: acme-shop
  parent: t7
  folder: /home/dev/acme-shop-checkout
  inbox thread: msg_01EXAMPLE
  attention: 1 open question, 0 actions
  needs you: open question
```

`inbox thread` and `attention` appear for a session with a linked thread (`attention: unknown`
when it could not be read, `attention: not checked (finished)` for a finished terminal, whose
thread is never read), `needs you` (`blocked`, `error`, `open question` or
`open action`) when it applies, and `view of` for a view tab. A missing or stale folder is
marked after the folder and warned about on stderr, as for `map`. `--no-extras` works as for
`map`.

### herdrmap page [--port N] [--once] [--attention NAME]

Serves the session graph on `http://127.0.0.1:N/` (default port 8765; `--port 0` picks a free
one). The server listens on 127.0.0.1 only and answers only requests addressed to
`127.0.0.1` or `localhost`. The page re-reads the graph every 5 seconds and redraws; Ctrl-C
stops the server. `--once` prints the page as one self-contained HTML file to stdout and exits
(it does not refresh), for tests or for attaching somewhere.

The page draws the home bases first (as a row of cards), then one tree per project (a
"standalone sessions" toggle in the header adds the standalone sessions). Cards are always drawn at full size: a card's children
wrap onto as many rows under it as the window needs (children without children of their own
first, then the HEADs with theirs), at every depth, and the page scrolls down instead of
shrinking. Children on more than one row are indented, and their lines run down the gutter
on the left. The layout is redone when the window's width changes. Each session is a card:

- HEAD when it has live agent children, otherwise THREAD.
- One status pill, the first that applies: **Needs you** (its agent says it is blocked or hit an
  error, or its linked Inbox thread has open questions or action items; the pill names which:
  "Needs you: blocked", "error", "question" or "action"), **Building** (its agent is working), **Waiting n/m** (a HEAD with
  m live agent children, n of them done, n below m), then **Done** (its agent reported done)
  or **Idle** (anything else). A HEAD whose children are all done is not waiting: it shows its
  own Done or Idle.
- A session's goal and Inbox thread each come from the first workset that has it (see
  "How sessions are placed" for the order), so they may come from different files.
- The title: the session's workset goal, else the title the session's program set, else its
  name, else its address. A long title is clamped on the card; hovering the card shows it in
  full, with the address and Inbox thread.
- Bottom left: agent and model (the model from `--model` on its command line, when present),
  on project and standalone cards alike.
  Bottom right: "unblocks N", the number of WAITING heads above it.
- Lines: a solid line from a parent down to a THREAD child; a dashed arrow from a HEAD child up
  to its parent (a head waiting on a head). Lines run only inside a project: a card whose
  parent is in another project, or is a home base, is a top of its tree and carries a small
  note, "started by <parent's name, else address>", instead.
- Needs-you cards have an orange border; building cards a blue one.

A stream links to its Inbox thread through a line in its workset labelled "Inbox thread": after
any list bullet or heading marks, the line starts with "Inbox thread" (in bold or not,
optionally followed by a word or two) and a colon, as in `Inbox thread: msg_...`,
`- Inbox thread owned: msg_... (name ...)` or ``**Inbox thread:** `msg_...` ``. The first such
line with a `msg_...` id wins, and the first id on it. Only when no labelled line has an id
does any line that mentions "Inbox thread" (any case) and has an id count, so a goal that
mentions another thread does not win over the stream's own label line. Attention is read with
`--attention` (or `HERDRMAP_ATTENTION`): `plannotator` (default) runs
`plannotator inbox call read_thread '{"asked_by": "anyone", "project_path": <folder>}'` once
per project folder, where the folder is the one whose workset named the thread, then
`plannotator inbox call read_thread '{"thread_id": <id>, "asked_by": "anyone", "limit": 1}'`
for each linked thread that no folder listing had (a thread that belongs to another Inbox
project). The Inbox's `questions.open` counts open action items too, so herdrmap stores open
questions as `questions.open` minus `questions.actions`; the by-id read gives the same
numbers from its `open_questions` (entries in state `open`: kind `action` are actions, the
rest questions; a picked, unsent one is in neither; `open_questions` covers the whole thread
whatever the limit). A thread with only an action item is `open_action`. A thread is read by
id only when every folder it was linked from was read: a folder read that could not run at all
(missing program, timeout, OS error) leaves its threads unknown; a folder read that exits with
an error still falls back. The by-id reads share one
deadline (one timeout), and none starts after one has timed out or could not run. A thread id
the Inbox does not know stays unknown without a warning. `none` reads nothing. A failed, slow
(10 seconds) or missing read leaves that attention unknown and logs a warning (once per run);
the page still draws. After a folder read (or a by-id read) that timed out or whose program could
not run (missing, not executable), herdrmap does not read that folder (or thread) again for 60
seconds: until then its attention is unknown at once (logged at debug), while every other
folder and thread is read as usual. So a page with one hung Inbox project neither waits 10
seconds on every refresh nor loses the attention of the projects that answer. The first read
after that tries again, and one that completes ends the pause. A read that exits with an error
or prints unreadable output does not pause anything. One-shot commands
(`map`, `show`) read once and are unaffected. Titles and models come from the same hc snapshot
the terminals come from (see Hosts); only when that snapshot could not be read does herdrmap ask
`hc get <address> --json` per project session (several at once, 3 seconds each).

`GET /graph.json` returns the graph (a host failure gives HTTP 503 with
`{"version": 3, "error": "..."}`):

```json
{
  "version": 3,
  "home_bases": [<card>, ...],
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
  "status": {"kind": "waiting", "done_children": 1, "live_children": 2, "reason": null},
  "unblocks": 1,
  "project": "acme-shop",
  "parent": "t7",
  "depth": 1,
  "inbox_thread": "msg_01EXAMPLE",
  "attention": {"open_questions": 0, "actions": 1},
  "badges": [
    {"label": "checkout-flow \u00b7 2 uncommitted", "tone": "warn",
     "short": "checkout-flow", "detail": "2 uncommitted"}
  ],
  "started_by": null
}
```

`kind` is `head` or `thread`; `status.kind` is `needs_you`, `building`, `waiting`, `idle` or
`done` (the child counts are null unless it is `waiting`; `reason` is null unless it is
`needs_you`, then `blocked`, `error`, `open_question` or `open_action`); `badges` are the plugins' short labels (`tone` is `neutral`, `good` or `warn`; `label` is always the whole text; `short` and `detail`, optional and null when absent, split it so the page can shorten only `short` with "…" and keep `detail` whole, drawn as "short · detail"; without both the page draws `label`, shortened at its end). `attention` is null when the
session has no linked thread or its thread could not be read; `project` is null for a
home-base or standalone card; `started_by` is the parent's name (else its address) when the
parent is not a card of the same project, else null. Cards are in tree order, each right after
its parent; `edges` only join two cards of the same project.

### Link and start

These are the only commands that change anything on the host. herdrmap records its links in
hc labels on the terminal (`herdrmap.parent`, `herdrmap.inbox-thread`, and the marker
`herdrmap.linked=1`); hc cannot re-parent a running terminal.

- `herdrmap link <session> [--to <orchestrator>] [--thread msg_...] [--json]` records the
  orchestrator, the Inbox thread or both for a session; with neither it is a usage error
  (exit 2). With only `--thread` it writes only `herdrmap.inbox-thread` (and the marker),
  leaves `herdrmap.parent` and `herdrmap.parent-name` as they are, and refuses (exit 13) a
  session that is not a live agent session; this is how an orchestrator, which has no parent,
  gets its own thread. Its `--json` has `"parent": null` (no orchestrator was given, whatever
  link the session keeps). The session and `--to` are each a session address or an exact
  name; a name shared with finished or non-agent terminals means the one live agent session
  that has it. `herdrmap.parent` always holds the orchestrator's full address (`machine/t7`
  for another machine; a bare address is local). `herdrmap.parent-name` also holds its name
  (`build-box/box-lead` for another machine; a bare name is local) when exactly one live
  terminal on its machine has that name and the name, as a selector, picks it out (so not when
  a live agent on another machine shares it, or when it is another terminal's address);
  otherwise re-linking removes it. The name follows the orchestrator when it restarts under a
  new address: the link goes to the live agent session with that name on that machine, never
  the linked session itself; when several live terminals have the name, the one live agent
  session among them wins (an old terminal left as a shell does not count), and when several
  live agent sessions have it the name is ignored (warned once per run). Without a match by
  name the address is used, and an address is never read as a name. **A link wins over hc's
  own parent** while the linked orchestrator is a live agent session; when it is stale
  (finished, gone, not an agent), the session falls back to hc's parent. `map`, `show` and the page always show the resolved
  address as the parent. `--thread` replaces the stored thread; re-linking without it keeps the
  stored one (the output shows the thread actually stored). It refuses (exit 13) when the
  orchestrator is the session itself or one of its descendants (a cycle), or when either side
  is not a live agent session.
- `herdrmap unlink <session> [--json]` removes both links (orchestrator address and name,
  and thread); the session falls back to hc's parent. It matches any session by address or name, and refuses
  (exit 13) when hc's parent sits under the session through the current links, since falling
  back would make a cycle.
- `herdrmap start <name> --under <orchestrator> [--cwd DIR] [--thread msg_...]
  [--end-with-orchestrator] [--json] -- <command...>` starts the command in a new terminal
  under the orchestrator (`hc run --bg --parent --outlive-parent`, with the link labels set,
  the orchestrator's name recorded as for `link`, except when the stream has the same name), in the orchestrator's folder
  unless `--cwd` says otherwise. For a local orchestrator `--cwd` may be relative or start with `~`; for one on
  another machine it is passed on unchanged and must be absolute (a usage error otherwise).
  The stream keeps running when its orchestrator's program ends; `--end-with-orchestrator`
  drops `--outlive-parent`, so it ends with its orchestrator, as an hc child does by default.
  The name is 1-32 characters of `a-z 0-9 - _`. It prints the new address; `--json` prints
  `{"version": 3, "address": ..., "name": ..., "parent": ..., "cwd": ...,
  "outlives_orchestrator": true}`.

A linked Inbox thread comes before a workset's "Inbox thread:" line, for any session
(orchestrators included) and on the page as well; its project folder is the orchestrator's,
else the session's own (the local one), as for worksets. An orchestrator linked to its own
thread gets that thread's attention and needs-you in `map`, `show` and the page.

How herdrmap reads links: the hc snapshot (see Hosts) carries every terminal's labels, so
links are read from it directly, marker or not. Every link still sets the fixed marker
`herdrmap.linked=1`: the fallback read (`hc ls --json` carries no labels, and `hc ls --label`
only matches an exact value) uses one `hc ls --all --json --label herdrmap.linked=1` to find the
linked terminals and one `hc get` each to read their labels.

### Global option: --host

`herdrmap --host <name> map` picks the terminal host to read. The default is `hc`; the
environment variable `HERDRMAP_HOST` sets it too (the option wins). An unknown name is a usage
error.

## How sessions are placed

- Only agent sessions take part: a terminal whose agent reports a status, whose program is
  a known agent (`claude-code`, `claude`, `pi`) that has not reported yet, or whose
  foreground program is one. The foreground program counts when its basename is a known agent
  (`claude --resume` run from a shell, which hc may still list as `zsh` with no status), or
  when it is `node` or `bun` and its script (the first argument that is not an option) has a
  known agent's basename or ends in a known entry point (`.../claude-code/cli.js`,
  `.../pi-coding-agent/dist/cli.js`). Nothing else on the command line is looked at. Such a
  session shows the agent it runs (`claude`) rather than the shell, whatever status it reports. Shells, dev servers and
  the like never join a project.
- A view tab is never a session: a terminal labelled `view-of=<stream>`, or whose foreground
  program is `hc attach <terminal>`. hc reports it as the agent it shows, with that agent's
  status, but herdrmap gives it the role `view`: never a stream, never standalone, never a
  parent. With `--all` it is listed under `other` as `view of <stream>` (the label's value,
  else the attach target, as written: a name or an address).
- A session's parent is the first live agent session (other than itself) among: its
  herdrmap link (`herdrmap link`, `start`: by the name it recorded, then by the address it
  recorded), the terminal the host says started it, then the session its workset's `Parent:`
  line names, when exactly one other live agent session has that name (several: no parent,
  with one warning per run). A workset parent is skipped when it would close a cycle with the
  link and host parents, so it never wins over them. A parent that is gone, finished or not an agent session counts as no
  parent, and the next source is tried. A parent may be in another project.
- Projects are folders. A session's folder is, on this machine, the main folder of the git
  repository it is in (a worktree counts toward its repository, found from the `.git` files
  without running git). Outside git, and for a session on another machine (whose folder is not
  read), it is the sibling `<name>` of the nearest `<name>-worktrees` folder at or above it
  (`/home/dev/acme-shop-worktrees/checkout` counts toward `/home/dev/acme-shop`), else its
  own folder. A folder on another machine is that machine's: the same path on two machines is
  two projects.
- Roles: an orchestrator that hc labels `pan.role=orchestrator` is a `home_base` when at
  least one of its live children is itself labelled an orchestrator (whatever else it
  started); otherwise it is an `orchestrator` of its own folder's project (also when it has a
  parent, no children, or children that all work in other folders). Without the label, a
  session started by a home base is a one-off: `standalone` (its `parent` is kept), or an
  `orchestrator` when it started sessions of its own; a session with any other parent is a
  `stream`, one with no parent and live children is an `orchestrator`, and any other is
  `standalone`. Only hc's snapshot carries labels, so on the fallback read
  (see Hosts) no session is labelled.
- The sessions of one folder are a project when at least one of them is an orchestrator or a
  stream; a standalone session there is listed in that project with the role `standalone`.
  A standalone session alone in its folder (or sharing it only with other standalone
  sessions; a home base's one-offs included) is in the standalone list, and a home base is in no project. Inside a project the
  tree uses only parents in the same project: a session whose parent is in another project (or
  is a home base) is a top of its project's tree, keeps its `parent` and has depth 0.
- A project's label is its folder's name; its root is its one orchestrator, else the first top
  of its tree in the host's order. A folder may have several orchestrators.
- Every live agent session on this machine with a name has a workset at
  `<main folder>/.sessions/<name>/workset.md`, where the main folder is the main working
  folder of the repository its folder is in (for a git worktree, the main repository's
  folder, found from the `.git` files without running git), or its own folder outside git.
  A stream also has the older `docs/streams/<name without "stream-">/workset.md` under its
  orchestrator's folder (the nearest orchestrator or home base above it), then under the
  stream's own folder. Each of the goal, the Inbox
  thread and the `Parent:` name comes from the first of these that has it, `.sessions`
  first; a thread's folder is the folder whose workset named it (the main folder for
  `.sessions`). A name that would leave its folder (empty, `.`, `..` or with a `/`) is not
  read, and a folder on another machine is never read. So a stream on another machine gets
  its goal from its orchestrator's `docs/streams` folder when that orchestrator is on this
  machine, and has no goal otherwise. A `.sessions` workset has the lines `Session:`,
  `Parent:` (a session name), `Goal:` and `Inbox thread:`. The first `Goal` heading or
  line wins (`## Goal`, `## Goal (v2)`, `**Goal:** ...`, `- Goal: ...`); the goal is the first
  content line after it, skipping subheadings deeper than a Goal heading (`## Goals`,
  `### Must`, `- Ship it.` gives "Ship it."), cut to 120 characters.
- The branch is read once per distinct local folder, for live agent sessions only, with a 3
  second limit. Sessions on another machine never get a branch.
- A live agent session needs you when its agent says `blocked` or `error` (first), or its
  linked Inbox thread has open questions, then open action items.
- Finished terminals never join a project and never count as a parent; they appear only in
  `other` (with `--all`) and can be found with `show`.

## JSON

Both commands print an object with `"version": 3` (as do `link`, `unlink` and `start` with
`--json`, and the page's `/graph.json`). The version changes only when a key is removed or
changes meaning; new keys may appear without a bump. `worktree ls --json` has its own version,
still 1.

The JSON shape is a public contract: changes are additive within a version; a version bump is announced in the CHANGELOG.

Added within version 3: a badge may carry `short` and `detail` (both optional, null when
absent) beside its unchanged `label`; see the card above. Projects are grouped by folder
(see "How sessions are placed"), so the map gains `home_bases` (a list of sessions, before
`projects`), each project gains `folder` and `machine`, `role` gains `home_base`,
`depth` counts inside the project, `workset_parent` can set `parent`, and the page's graph
gains `home_bases` (cards) and the card key `started_by`. The `worktree` extras gain
`folder_verdict`, `branch_verdict`, `trunk` and `last_commit_at` (see Worktrees).

Changes from version 2:

- `attention.open_questions` no longer counts action items: it is the Inbox's open count minus
  its open action items, which are only in `actions`. A thread with only an action item has
  `needs_you` `open_action`, not `open_question`.
- `link --json` has `"parent": null` when only `--thread` was given (the session's
  orchestrator links are kept, not reported).

Changes from version 1:

- `needs_you` (new on sessions) and the card status `needs_you` also cover an agent that says
  `blocked` or `error`, not only open Inbox questions or actions; the card status gains
  `reason`.
- `agent` can name the agent running in a terminal's foreground (`claude`) where version 1
  showed the program the host names (`zsh`).
- `role` has the new value `view`, for view tabs, which version 1 listed as sessions.
- New session keys: `attention`, `needs_you`, `view_of`, `folder_problem`.

`herdrmap map --json`:

```json
{
  "version": 3,
  "home_bases": [<session>, ...],
  "projects": [
    {
      "label": "acme-shop",
      "root": "t7",
      "sessions": [<session>, ...],
      "folder": "/home/dev/acme-shop",
      "machine": null
    }
  ],
  "standalone": [<session>, ...],
  "other": [<session>, ...]
}
```

`projects[].sessions` lists each top of the project's tree in the host's order (the
orchestrator, a session whose parent is in another project), each followed by the sessions
under it, each right after its parent. `label` is the folder's name, `folder` its path
and `machine` null on this machine, else the machine the folder is on. `home_bases` is
always present (an empty list without home bases).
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
  "inbox_folder": "/home/dev/acme-shop",
  "attention": {"open_questions": 1, "actions": 0},
  "needs_you": "open_question",
  "view_of": null,
  "folder_problem": null,
  "extras": {
    "worktree": {"path": "/home/dev/acme-shop-checkout", "repo": "acme-shop", "branch": "checkout-flow",
                 "is_main": false, "uncommitted": 2, "ahead": 3, "merged": false,
                 "folder_verdict": "in_use", "branch_verdict": "open", "trunk": "main",
                 "last_commit_at": "2026-11-30T09:12:00Z"}
  }
}
```

| Key | Meaning |
| --- | --- |
| `address` | The host's id for the terminal. |
| `name` | Its name, or null. |
| `place` | Where the host shows it (`space`, `tab`, each nullable), or null. |
| `cwd` | The folder it started in. |
| `machine` | null on this machine, else the other machine's name. |
| `agent` | The program the host names, or null; the agent running in the foreground when the host names a shell that resumed one. |
| `status` | `idle`, `working`, `blocked`, `done`, `error`, `none` (reports none) or `unknown`. |
| `state` | `live` or `finished`. |
| `role` | `orchestrator`, `stream`, `standalone`, `home_base` (only in `home_bases`) or `view` (a view tab, only in `other`). |
| `parent` | The live parent's address (it may be in another project, or a home base), or null. |
| `depth` | The depth inside its project's tree: 0 for a top (an orchestrator, a session whose parent is in another project) and for a session outside a project, 1 for the sessions under a top, and so on. |
| `branch` | The checked-out git branch, or null. |
| `goal` | The session's workset goal, or null. |
| `inbox_thread` | The session's Inbox thread id: its `herdrmap link` thread (any session), else its workset line; or null. |
| `inbox_folder` | The folder whose workset named that thread (the thread's project), or null. |
| `workset_parent` | The session name on its workset's `Parent:` line, or null. It sets `parent` only when neither a herdrmap link nor the host names a live parent, and exactly one live agent session has that name. |
| `attention` | `{"open_questions", "actions"}` of its Inbox thread, or null (no thread, not read, or `--attention none`). `open_questions` excludes action items (it is the Inbox's open count minus its actions); `actions` counts the open action items. |
| `needs_you` | `blocked`, `error`, `open_question`, `open_action` or null; set for live agent sessions only. |
| `view_of` | For a view tab, the session it shows (a name or an address as written), else null. |
| `folder_problem` | `missing`, `not_a_work_tree` or null; checked for live agent sessions on this machine. |
| `extras` | What plugins add, keyed by plugin name (`{}` without plugins). Additive: a plugin's keys may grow without a version change. |

`herdrmap show --json` prints either a project or a session:

```json
{"version": 3, "kind": "project", "project": {"label": "acme-shop", "root": "t7", "sessions": [...]}}
{"version": 3, "kind": "session", "session": {<session>}, "project": "acme-shop"}
```

For a session, `project` is the label of its project, or null when it is in none (a home
base, a standalone session or another terminal).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success. |
| 1 | Not herdrmap's: an unexpected Python error (a bug; please report it). |
| 2 | Not herdrmap's: a usage error from Typer, such as an unknown option or `--host`, or `link` with neither `--to` nor `--thread`. |
| 3 | The host could not be read: its program is missing, failed, timed out or printed unreadable output. |
| 4 | `show`: nothing matches the selector. `worktree rm`: the path is not a git worktree. |
| 5 | `show`: the selector is the label of more than one project or the exact name of more than one session (the candidates are listed on stderr). |
| 6 | `page`: the port cannot be used (taken, or not allowed). |
| 7 | `worktree rm`: the folder is `keep` (uncommitted files, unpushed commits, or something git could not read), and no `--force`; or it holds precious ignored files and `--yes` was given without `--force`. |
| 8 | `worktree rm`: always refused, even with `--force`: a live session is inside the worktree, or it is the main worktree. |
| 9 | `worktree rm`: you answered no at a prompt (removing it, or deleting its precious ignored files); nothing was removed. |
| 10 | `worktree rm`: git could not remove the worktree. |
| 11 | `worktree rm`: the worktree's folder is already gone from disk; run `git worktree prune` in its repository to tidy git's record (herdrmap does not run it). |
| 12 | `link`, `unlink`, `start`: the host refused or failed the change. |
| 13 | `link`, `start`: refused: it would make a cycle, or a side is not a live agent session. |

Errors go to stderr as one line; stdout stays empty.

## Hosts

herdrmap reads terminals through one small seam, `TerminalHost` (in `src/herdrmap/core/seams.py`).

- `hc` (herdr-core): the only host today. herdrmap runs `hc events --json`, reads its first
  line (a snapshot of every terminal here and on connected machines, finished ones too, with
  labels, command line, foreground program and title) within 5 seconds, and then stops it (it
  is killed and reaped on every path; a helper that keeps its output open cannot hang the
  read). That one read gives the map, the links and the page's titles and models. When it fails
  (an error, no line in time, a line that is not a snapshot) herdrmap warns once and falls back
  to `hc ls --all --json`, the link-marker listing and `hc get` per linked terminal (and per
  project session for the page). A snapshot read that timed out, could not start or printed
  something that is not a snapshot is not tried again for the rest of that run, so the page
  does not pay 5 seconds on each refresh. In the fallback, view tabs and resumed shells cannot
  be told apart, since `hc ls` carries no labels and no foreground program. Writes (`link`,
  `unlink`, `start`) are unchanged.
- Rex: planned, behind the same seam. It will be one more adapter; nothing else changes.

### Adding a host

1. Write `src/herdrmap/data/<host>.py` with a class whose `list_terminals()` returns
   `core.models.Terminal` values in the host's natural order, and whose
   `describe_terminals(addresses)` returns a title and model per terminal it can describe
   (an empty dict is fine). The adapter owns everything
   host-specific: parsing its output, splitting its place label into `space` and `tab`,
   setting `machine`, and resolving each `parent` to a full address (or filling it from a
   links file when the host has no parent links). Raise `HostError` when the host cannot be
   read.
2. Add one entry to `HOSTS` in `src/herdrmap/data/hosts.py`.
3. Add adapter tests under `tests/unit/` that feed it made-up output.

An attention source (what a linked thread asks of the person) works the same way: implement
`core.seams.AttentionSource` in a `data/` module and add one entry to `ATTENTION_SOURCES` in
`src/herdrmap/data/attention.py`.

## Plugins

A plugin adds to herdrmap without changing it: fields on each session (`extras` in the map
and show JSON, keyed by the plugin's name), short badges on page cards, and its own commands
(`herdrmap <plugin name> ...`). A plugin that fails to load or fails while running is skipped
with a warning; map, show and page still work.

### Configuration

An optional JSON file at `~/.config/herdrmap/config.json` (`HERDRMAP_CONFIG` points
elsewhere):

```json
{
  "plugins": ["worktree"],
  "worktree_roots": ["~/code", "~/work"],
  "scan_app_worktree_folder": true,
  "app_worktree_folder": null,
  "worktree_fetch": false,
  "worktree_trunks": {"~/code/acme-shop": "origin/release-2"},
  "worktree_stale_days": 30,
  "worktree_rebuildable": ["*.sqlite", "fixtures"]
}
```

`plugins` lists the enabled plugins; leave it out to enable every installed one, or use `[]`
for none. `worktree_roots` are folders the worktree plugin also scans. The plugin also scans
the Herdr app's worktree folder (see Worktrees); `"scan_app_worktree_folder": false` turns
that off and `app_worktree_folder` names a folder to use instead of the app's.
`"worktree_fetch": true` makes `worktree ls` fetch by default (see Fetching below).
`worktree_trunks` sets a repository's trunk (see Worktrees): the key is the repository's main
worktree folder, which must be absolute or start with `~` (other keys are ignored with one
warning), the value a branch, as `origin/release-2` or `release-2` (`origin/release-2`
falls back to the local `release-2` until origin's is fetched).
`worktree_stale_days` (default 30, a whole number of at least 1) is how many days without a
commit make a pushed, unfinished branch `stale`. `worktree_rebuildable` adds names or simple
fnmatch patterns to the list of ignored files that can be rebuilt (see Worktrees). A value of
either that is not valid is warned about once and its default used; the rest of the config
still counts.
herdrmap never writes this file.

### Writing a plugin

1. Write a class with a `name` property, `contribute(terminals)` and `command_group()` (see
   `Plugin` in `src/herdrmap/core/seams.py`). `contribute` gets every terminal the host lists
   and returns a `PluginContribution`: `extras` (JSON-ready values by session address) and
   `badges` (a list of `Badge(label, tone, short, detail)` by session address; `label` is the
   whole text, and the optional `short` and `detail` split it so the page shortens only
   `short` and keeps `detail` visible). `command_group` returns a
   Typer app or None; its commands find the chosen host through
   `context.find_object(CommandContext).open_host()`.
2. Expose a factory that takes the user's `Settings` and returns the plugin, and declare it in
   your package's `pyproject.toml`:

   ```toml
   [project.entry-points."herdrmap.plugins"]
   acme-tags = "acme_tags.plugin:create_plugin"
   ```
3. Install your package next to herdrmap (for example `uv tool install --editable . --with
   <your package>`). A plugin may use herdrmap's `core`, `utils` and `data` modules.

## Worktrees

The `worktree` plugin ships with herdrmap and loads like any other plugin. It shows which
session works in which git worktree, and removes worktrees that are safe to remove.

It looks at the repositories that hold a live session's folder, plus each repository in a
configured root (the root itself and the folders directly under it), plus the repository of
each worktree in the Herdr app's worktree folder, each repository once. That folder is
`worktrees.directory` in `~/.config/herdr-app/settings.json` (`$HERDR_APP_HOME/settings.json`
when set), else `~/.herdr/worktrees`, laid out as `<folder>/<repo>/<branch>`. A missing file
or folder is fine; a malformed file logs one warning and the default folder is used.
A session owns the deepest worktree that holds its folder; an owner is live while its
terminal runs, and gone when it has finished or no terminal is there.

### herdrmap worktree ls [--orphans] [--folder VERDICT]... [--state STATE]... [--size] [--check-prs] [--fetch | --no-fetch] [--json]

```
REPO       BRANCH         OWNER     DIRTY  UNPUSHED  VS TRUNK  LAST COMMIT  FOLDER             STATE          PATH
acme-shop  main           -         0      0         -         2h           keep: main folder  open           /home/dev/acme-shop (main folder)
acme-shop  checkout-flow  t48 live  2      3         +3 -120   4d           in use             open           /home/dev/acme-shop-checkout
acme-shop  new-filters    -         0      0         +2 -45    3mo          safe               done (squash)  /home/dev/acme-shop-filters
acme-shop  old-search     t12 gone  0      1         +1 -310   50d          keep: unpushed     stale          /home/dev/acme-shop-search
acme-shop  stream-a       -         0      0         +0 -0     6d           ask                done           /home/dev/acme-shop-data

acme-shop: 2 folders gone (acme-shop-cart, acme-shop-pricing); run: git -C /home/dev/acme-shop worktree prune
acme-shop: checked against origin/main 3h ago (run herdrmap worktree ls --fetch)
```

- The table is for people: its cells hold spaces (`+3 -120`, `keep: main folder`) and its
  columns may change, so scripts should use `--json`.
- One row per worktree whose folder exists, grouped by repository. The columns:
  - REPO, BRANCH (`(detached <commit>)` for a detached HEAD) and OWNER (the session's
    terminal, `live` or `gone`, else `-`).
  - DIRTY: uncommitted entries (below).
  - UNPUSHED: commits on no remote-tracking branch and not on the trunk (JSON `unpushed`).
  - VS TRUNK: `+<ahead> -<behind>` against the trunk (JSON `ahead_of_trunk` and
    `behind_trunk`), `+0 -0` when level; `-` for the trunk's own branch and a detached HEAD.
  - LAST COMMIT: how long ago HEAD was committed: `now` (under a minute), `12m`, `3h`,
    `4d` (under 60 days), `3mo` (under 24 months), else `2y`.
  - FOLDER: the folder verdict (below): `safe`, `ask`, `in use`, or `keep: <reason>`
    (`main folder`, `uncommitted`, `unpushed`, `unknown`).
  - STATE: the branch verdict (below): `done`, `open`, `stale` or `unknown`; a branch
    done by other than plain ancestry says how: `done (squash)`, `done (rebase)`,
    `done (empty)` or `done (pr)`. `-` for a detached HEAD.
  - SIZE: only with `--size`.
  - PATH: the folder; the main folder's ends in `(main folder)`, so `main` in BRANCH is not
    read as the folder.
- A gone folder (git still lists it, but it is missing from disk) is not a row: each
  repository with gone folders gets one line under the table naming them by folder name (the
  last part of the path, or `<parent>/<name>` when two share a name; at most 5, then
  `and N more`) and the command to run, `acme-shop: 3 folders gone (acme-shop-cart,
  acme-shop-docs, acme-shop-pricing); run: git -C /home/dev/acme-shop worktree prune`
  (herdrmap never runs it). JSON still lists them, unless `--folder` or `--state` is given
  (below).
- `--folder safe|ask|keep|in-use` and `--state done|open|stale|unknown` list only the
  worktrees with that verdict; each can be given more than once (any of the values), and
  different filters, `--orphans` too, must all match. They apply to the table and to
  `--json` alike (JSON then lists only the matching worktrees, in the same document), and
  with either one a gone folder is left out of the JSON too, so both list the same worktrees. A
  detached HEAD has no branch verdict, so `--state` never lists it. The lines under the table
  still cover every worktree.
- REPO, BRANCH and OWNER are at most 40 terminal cells wide (cut with "…"), columns line up by
  terminal cells, and control characters are escaped, as in `map`; PATH is never cut.
- DIRTY counts uncommitted entries as `git status` shows them (untracked files count, an
  untracked folder counts once, ignored files do not); `worktree rm` lists every file.
- A count git could not read (a failure or a timeout) shows as `?` (null in JSON): it is
  unknown, never zero, and such a worktree is never an orphan.
- The default branch is origin/HEAD's branch, else `main`, else `master`. A worktree is
  compared with the newest of its refs (after the fetch, with `--fetch`; see Fetching): the remote-tracking branch of the
  remote the local default branch pulls from, origin's, and the local branch. A ref that shares
  no history with origin's (with the local branch when origin has none) is left out, so a
  remote holding an unrelated project is never compared with. When one contains another, only
  the newer counts, so a stale local `main` behind `origin/main` no
  longer inflates `ahead`. When they have diverged, each newest ref counts: merged into any of
  them is merged, and `ahead` counts the commits on none of them. JSON `compared_to` names the
  first (`origin/main`, or `main` without a remote), and `merged_into` the ref a merged
  branch matched.
- JSON `ahead` counts the commits that are not on the default branch.
- Each repository also has a **trunk**, the branch its work is based on, which can differ
  from the default branch (branches cut from a long-lived `release-2` while `main` is far
  behind). It is the branch set in `worktree_trunks` (see Configuration); else the
  remote-tracking branch that the most local branches track, counting only branches that
  track a branch with another name than their own (a branch pushed with `-u` tracks its own
  copy, which says nothing about its base) and needing at least 2 of them (a tie with the
  default branch goes to the default branch, other ties to the first by name); else the
  default branch. It is read from the upstreams git already stores, in the same refs read,
  and compared the way the default branch is (its newest local and remote-tracking refs).
  A configured branch that does not exist gives one warning and the worked-out trunk is used.
  VS TRUNK and STATE compare with it; a line under the table names a trunk that is not the
  default branch:
  `acme-shop: trunk is origin/release-2 (most branches track it)`, or `(set in config)`.
- A branch is merged (JSON `merged`, `merged_by` `git`) when its tip (read as `refs/heads/<branch>`, so a same-named tag
  never stands in for it) is on the default branch. Otherwise herdrmap compares patch-ids
  (`git patch-id --stable`) with the default branch's commits since the merge base:
  `squash` (STATE `done (squash)`) when the branch's whole change since the merge base is
  exactly one of them (a squash merge), `rebase` (`done (rebase)`) when each of the
  branch's own commits is exactly one of them (a rebase merge), `no_changes`
  (`done (empty)`) when the branch changes nothing since the merge base. The diffs
  are read with `git diff-tree` and fixed options, so your diff settings do not change them. A squash
  that was edited while merging does not match and stays not merged. Past 2000 commits on the
  default branch since the merge base, when git fails or times out, or when a change of the
  branch has no patch-id, it is unknown (`merged` null), never not merged. Patch-ids are kept in `~/.herdrmap/cache/patch_ids.json` (by commit, so they never go
  stale), which makes repeat runs fast. So are merge bases, ancestry, ahead counts and settled
  squash verdicts, in `~/.herdrmap/cache/commit_facts.json` (by the commits they name; not for
  shallow repositories or ones with grafts or replace refs). Uncommitted files are always read
  live, and `worktree rm` reads everything live, patch-ids included (no cache file at all).
- With `--check-prs`, a merged GitHub pull request for the branch also counts (`pull_request`, STATE `done (pr)`),
  but only when the pull request's head commit is the tip or comes after it: a branch name
  re-used for new work stays unmerged. This asks
  `gh pr list --head <branch> --state merged --json number,headRefOid` (read only).
- Under the table, in this order: the gone-folder lines (above), the trunk lines, one line
  per repository whose fetch this run failed
  (`acme-shop: fetch failed (network); showing what git already knew`), then the freshness
  of the repositories with a remote last fetched more than an hour ago, or never, since VS
  TRUNK, STATE and the merge facts are only as fresh as that: one such repository gets its own line (below); several share one summary line,
  `19 repos last checked 2h+ ago (oldest acme-shop, 3d); run herdrmap worktree ls --fetch`
  (the youngest age as the floor, the oldest repository and its age), followed by the own line
  of each one that `--fetch` cannot refresh (the plain `git fetch` case below).
  The last fetch is the newer of herdrmap's own record of its fetches and the repository's
  and its worktrees' non-empty `FETCH_HEAD` times (a failed fetch leaves `FETCH_HEAD`
  empty). The age is in minutes, hours or days. When the time is herdrmap's own fetch, the
  line names the ref it refreshed (`acme-shop: checked against origin/main 3h ago`);
  otherwise it says `acme-shop: last fetched 3h ago`, and never fetched is
  `acme-shop: never checked against origin/main here`. The advice always clears the line:
  `(run herdrmap worktree ls --fetch)` when the default branch is compared with a
  remote-tracking ref, else `(run: git -C /home/dev/acme-shop fetch)` (and then
  `acme-shop: never fetched` when it never was). A fetch this run that succeeded drops it.
- `--size` measures each worktree with `du -sk` and keeps the result for an hour in
  `~/.herdrmap/cache/sizes.json`.
- An **orphan** is not the main worktree, is not on the default branch, has no live owner, is
  merged, and has no uncommitted files (all of it known, nothing `?`). `--orphans` lists only
  those; it is close to `--folder safe --state done` (which also judges unpushed commits and
  ignored files, and counts a merge into the trunk).
- `--json` prints `{"version": 1, "worktrees": [...]}`, one object per worktree with `repo`,
  `common_dir`, `path`, `branch` (null when detached), `head`, `is_main`, `missing`,
  `uncommitted`, `default_branch`, `compared_to`, `ahead`, `merged`, `merged_by` (`git`,
  `squash`, `rebase`, `no_changes`, `pull_request` or null), `merged_into` (null unless
  merged, and for a pull request), `owner` and `owners`
  (`{address, name, live}`), `on_default_branch`, `orphan`, `size_kib`, `last_fetched` (the
  repository's last fetch as an ISO time, or null), `has_remote`, `fetched` (true or false
  when this run fetched the repository, null when it did not try) and `fetch_error` (the
  short reason a fetch failed, else null) and `fetch_skipped` (`"recent"` when it was not
  fetched because it was fetched in the last 15 minutes, else null), `trunk` (the trunk's
  branch name), `trunk_source` (`setting`, `tracked` or `default`), `trunk_compared_to`
  and `ahead_of_trunk` (as `compared_to` and `ahead`, against the trunk; equal to them when
  the trunk is the default branch). `default_branch`, `compared_to`, `ahead`, `merged` and
  the other keys keep comparing with the default branch. Counts are null when they could not be read. The
  hints are text only. The version stays 1: the new keys and `merged_by` values are additive,
  and no key changed meaning or went away. Also, for the verdicts below:
  - `unpushed`: commits reachable from HEAD that are on no remote-tracking branch and not on
    the trunk (null when unknown).
  - `behind_trunk`: trunk commits HEAD does not have (null when unknown).
  - `last_commit_at`: HEAD's committer date, as an ISO time in UTC.
  - `upstream`: the branch's configured upstream (`origin/feature-x`), or null.
  - `upstream_gone`: true when the upstream is gone, false when it exists, null without
    one. With `--fetch`, gone means ls-remote did not list its branch on its remote (see
    Fetching), even while its remote-tracking ref is still here; otherwise git's own
    `[gone]` marker (the remote-tracking ref is missing).
  - `precious_ignored`: the ignored paths that are not rebuildable, relative to the worktree
    (a fully ignored folder once, as `data/`); null when the folder is not otherwise safe
    (they are not read then) or git could not read them.
  - `folder_verdict`: `safe`, `ask`, `keep` or `in_use`.
  - `folder_reason`: why it is `keep` (`main_folder`, `gone`, `unknown`, `uncommitted`,
    `unpushed`), else null.
  - `branch_verdict`: `done`, `open`, `stale` or `unknown`; null for a detached HEAD.
  - `branch_done_by`: how a `done` branch was merged (the `merged_by` values), else null.
- **Verdicts** (FOLDER and STATE in the table, `folder_verdict` and `branch_verdict` in
  JSON). The folder verdict is the first
  that applies: `in_use` (a live session's folder is inside it), `keep` for the main folder,
  a gone folder, anything git could not read (status, unpushed commits or ignored files),
  uncommitted files, then unpushed commits; `ask` when it is otherwise clean but holds
  precious ignored files; else `safe`. A detached HEAD's commits count as unpushed unless a
  local branch, a remote-tracking branch or the trunk holds them. The branch verdict is
  `done` when it is merged into the trunk by any route a merge is detected (above) (also a merged pull
  request with `--check-prs`), or into the default branch where that differs; `unknown`
  when git could not tell (never done or stale); `stale` when it is not done, its own remote
  branch exists and its newest commit (its own or that remote branch's) is older than
  `worktree_stale_days` (30); else `open`. Its own remote branch is its upstream when that
  is a remote-tracking branch that is not the trunk or the default branch (a branch made from
  `origin/main` tracks its base, not its own), else `<remote>/<branch>` of the same name
  (origin's first). The trunk's and the default branch's own branches are always `open`.
  A `done` branch's commits are on the trunk or the default branch in some form (also a
  squash or rebase), so its folder counts nothing as unpushed (JSON `unpushed` still shows
  the count): a branch whose upstream is gone is `done` with a `safe` folder when its
  changes are on the trunk, and otherwise its folder is `keep` (unpushed).
- **Ignored files** are read (by `ls`, `map`, `show` and `page`; `worktree rm` reads them
  for any folder it may remove) only for a worktree that is otherwise `safe` (not in use, not
  gone, nothing unknown, uncommitted or unpushed), with
  `git ls-files --others --ignored --exclude-standard --directory --no-empty-directory`, so a
  fully ignored folder is one entry and git does not look inside it; DIRTY's `git status` is
  unchanged and never counts them. A path with a part named `.venv`, `venv`, `node_modules`,
  `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.tox`, `.nox`, `dist`,
  `build`, `target`, `out`, `tmp`, `temp`, `.next`, `.nuxt`, `.svelte-kit`, `.astro`,
  `.angular`, `.turbo`, `.parcel-cache`, `.gradle`, `.cache`, `.terraform`, `coverage`,
  `htmlcov`, `.coverage`, `test-results`, `playwright-report`, `*.egg-info`, `*.pyc` or
  `.DS_Store` (or matching a `worktree_rebuildable` pattern) can be rebuilt; every other
  ignored path (`.env`, local databases, data folders, `terraform.tfstate`,
  `terraform.tfvars`) is precious. `map`, `show` and `page` never read them for a worktree in
  use.
- `unpushed` and `behind_trunk` are counted once per repository where git allows and kept
  in the commit fact cache; `last_commit_at` and the upstream come from the refs read
  herdrmap already makes.

#### Fetching

`worktree ls` does not fetch by default: it reads what git already knows, works offline, and
prints how old its picture is when that is over an hour (one summary line for several
repositories). With
`--fetch` (or `"worktree_fetch": true` in the config) it fetches each repository once before
reading merges, so a squash merged on the remote since your last fetch shows up. That is the
only write `worktree ls` makes, and it is narrow:

- Only the remotes the default branch is compared with (the remote the local default branch
  pulls from and origin, each when its remote-tracking branch exists and shares history), and
  only the default branch, then the trunk when it is not the default branch (its own fetch
  after the default branch's, from the trunk's remotes, with the same flags; a configured
  `<remote>/<branch>` is fetched from that remote even before you have its remote-tracking
  branch; a trunk deleted on the remote is not a failure):
  `git --git-dir <repo> fetch --no-tags --no-recurse-submodules --no-prune --no-write-fetch-head --no-auto-maintenance --no-write-commit-graph --refmap= <remote> +refs/heads/<default>:refs/remotes/<remote>/<default>`.
  No tags, no prune, no other branch, no maintenance; local branches, the index and working
  trees are never touched. Your `FETCH_HEAD` is never written, not even by a failed fetch
  (so this also works with `fetch.writeFetchHEAD=false`): herdrmap records the time of each
  successful fetch in `~/.herdrmap/cache/fetches.json` instead, by repository, and the last
  fetch is the newest of that and the non-empty `FETCH_HEAD` files.
- A repository with no remote, or whose default branch has no remote-tracking branch, is
  skipped (`fetched` null, no line). One last fetched (as above) less than 15 minutes ago is
  not fetched again (`fetched` null, `fetch_skipped` `"recent"`), also with
  `--fetch`, so repeated runs are fast; run `git fetch` yourself to refresh sooner.
- While fetching, one line goes to stderr when it is a terminal
  (`Fetching 22 repositories (up to 60s)...`, counting only the repositories due a fetch;
  nothing when none is); never to stdout, so `--json` stays clean.
- Never interactive: the fetch runs with `GIT_TERMINAL_PROMPT=0`, an empty `GIT_ASKPASS`,
  no `SSH_ASKPASS`, `GCM_INTERACTIVE=never`, no terminal and no stdin. `GIT_SSH_COMMAND` is
  `ssh -o BatchMode=yes -o ConnectTimeout=10` unless you set your own: your
  `GIT_SSH_COMMAND` (else `core.sshCommand`) is kept, with ` -o BatchMode=yes` appended
  only when it is a plain `ssh` command (no shell characters or quotes, no BatchMode of its
  own); anything else (plink, a wrapper script) is used as it is. With only `GIT_SSH` set,
  herdrmap leaves ssh alone. A repository that would need a password fails at once and is
  reported as `authentication`.
- Up to 6 repositories fetch at once; each has 20 seconds (a timeout reports the time it
  had), and the fetch phase 60, counted from its start and including the reads that decide
  what to fetch. After that no fetch starts and the running ones are killed (with every
  process they started) and reported, so the phase ends at about 60 seconds; a local git read
  already running then can add up to its own 10 second timeout. A repository the phase did
  not reach is reported as not started only when it would have been fetched. A fetch that
  ends on its own is never signalled, so helpers it leaves running on purpose (an ssh
  ControlPersist master) stay. The table still shows, from what git already knew.
- A fetch of your own (or a session's) running at the same moment can make herdrmap's fail
  briefly on the remote-tracking ref's lock; it is reported as `ref locked (another git
  process is using it)`, and the next run fetches again. Your fetch is not affected.
- After a repository's fetches succeed, one read-only `git ls-remote --heads <remote>` per
  remote the run needs (the default branch's and the trunk's remotes, and the remotes that
  branches with worktrees track), with the same never-interactive setup and within the same
  limits. It writes nothing to the repository and prunes nothing. An upstream whose branch
  it does not list is gone (JSON `upstream_gone`), and such a branch is not `stale`, even
  though its remote-tracking ref is still here. When it lists another commit for a branch's
  own remote branch than the remote-tracking ref holds (it moved since your last fetch of
  it), the branch is not `stale` either. Each successful listing is kept with herdrmap's
  fetch times in `~/.herdrmap/cache/fetches.json`, so a repository skipped as recent is
  judged by the same listing and the verdicts do not change between runs; a repository is
  skipped only when its fetch and every listing it needs are less than 15 minutes old (a
  recent fetch with an old or failed listing is only listed again). A failed listing does
  not fail the fetch; it gets its own line under the table
  (`acme-shop: could not list branches on origin: network; gone branches may show as
  present`, text only), and that remote falls back to git's own `[gone]` marker. Without
  a fetch, git's marker decides.
- `--fetch` fetches for one run; `"worktree_fetch": true` in the config makes that the
  default, and `--no-fetch` then skips it. The flag wins over the setting.
- `worktree rm` refreshes the one repository it is about to change before it decides (see
  below). `map`, `show` and `page` (the badges) never fetch. See
  decisions/0003-worktree-fetch.md.

Patch-ids are cached by commit, so they stay valid when a fetch moves a remote-tracking
branch. Every other git call here only reads, each with `--no-optional-locks` so a session
working in the repository is never blocked.

### herdrmap worktree rm <path> [--force] [--yes] [--no-fetch]

1. Plans the removal from local data. When it is refused whatever the remote says (the main
   worktree, a live session inside, a folder already gone, or a path that is no worktree), it
   stops there without fetching.
2. Otherwise refreshes the worktree's repository, and only that one: the same narrow fetch as
   `worktree ls --fetch` (same flags, never interactive, no tags, no prune, never writes
   `FETCH_HEAD`) of the default branch, then of the trunk when it differs, then of the
   worktree branch's own upstream when it has one (a trunk or upstream branch already deleted
   on the remote is fine), then one `git ls-remote --heads` per remote it needs (the
   default branch's, the trunk's and the branch's upstream remote), as in Fetching, so an
   upstream deleted on its remote is seen as gone (and its branch is not offered as stale).
   A failed listing is its own stderr line
   (`acme-shop: could not list branches on origin: network; gone branches may show as
   present`), not a failed refresh. It has 20 seconds, is not
   skipped when the repository was fetched in the last 15 minutes, and is recorded like any
   herdrmap fetch. So a branch merged on the remote since your last fetch counts as merged.
   On a terminal, stderr shows `Refreshing acme-shop from origin (up to 20s)...` first.
   If the refresh fails or times out, one line goes to stderr
   (`could not refresh acme-shop from origin: network; deciding on local data`) and `rm`
   goes on from what git already knew. `--no-fetch` skips the refresh (for offline use).
   The plan is then read again, live, from the refreshed refs.
3. Reads everything it decides on live, never from a cache (no commit facts, no patch-ids
   from earlier runs): the uncommitted files, the unpushed commits (on no remote-tracking
   branch and not on the trunk; none when the branch is `done`, as in `ls`), the ignored
   files (precious or rebuildable, as in `ls`, for any folder it may remove), the size of
   each precious one (measured like `du -sk`, without following symlinks, all within 5
   seconds; `?` when it could not finish) and both verdicts.
4. Prints exactly what would be lost: the uncommitted files, each commit not on the default
   branch, each unpushed commit, each precious ignored file with its size, the rebuildable
   ignored folders by name on one line, the branch, and whether the branch will be deleted
   too.
5. Refuses (exit 8), even with `--force`, when a live session's folder is inside the worktree
   (it names the session), and for a repository's main worktree. A folder already gone is
   exit 11 (below).
6. Refuses (exit 7) when its folder verdict is `keep`: `keep: uncommitted`,
   `keep: unpushed` or `keep: unknown` (git could not read something), unless `--force`.
   A branch that is pushed but not merged no longer needs `--force`: its clean folder is
   removed and the branch is kept (`kept: it is not merged`).
7. Asks "Remove this worktree? y/N" (also with `--force`); `--yes` skips this question.
8. When precious ignored files are there, lists them with their sizes and asks "Delete these
   too? y/N" (`git worktree remove` deletes ignored files with the folder). No removes
   nothing (exit 9). `--yes` alone never agrees to this: without `--force` it stops here
   (exit 7) and says so. `--force --yes` deletes them without asking; `--force` without
   `--yes` still asks. Rebuildable ignored files (`.venv`, `node_modules`, ...) are never
   asked about. When git could not read the ignored files (the folder is then
   `keep: unknown`, so this needs `--force`), rm asks "Could not read this folder's ignored
   files; git worktree remove would delete whatever is there. Delete them too? y/N" the same
   way: No is exit 9, `--yes` without `--force` stops (exit 7), `--force --yes` goes ahead.
9. Removes it with `git worktree remove` (`--force` only when you gave it); never by
   deleting the folder or any file itself.
10. Deletes the local branch when its branch verdict is `done` (merged into the trunk or the
   default branch by any route: ancestry, squash, rebase, no changes of its own), and only
   at the commit it checked: `git branch -d` first, and when git refuses (it does not see a
   squash, a rebase or a merge only on the remote), `git update-ref -d refs/heads/<branch>
   <commit>` naming that exact commit. It never runs `git branch -D`: it deletes only a
   branch herdrmap checked as done, and only at the commit it checked. A branch that moved
   since the check is kept (`Branch stream-checkout kept: it moved since it was checked.`).
   Never the default branch, the trunk or a branch checked out in another worktree. Messages:
   `Branch new-filters deleted (merged).`, `Branch stream-checkout deleted (merged by
   squash).`, `(merged by rebase)`, `(no changes of its own)`. An `open` or `unknown`
   branch is kept and rm says why (`Branch old-cart kept: it is not merged.`).
11. A `stale` branch (not done, its own remote branch still on the remote, no commit for
   `worktree_stale_days`): the summary shows the commit its remote branch is at, and after
   the folder is removed rm asks, for this branch, every time:
   `Its remote branch origin/old-search has no commits for 45 days. Delete it on origin and
   here? [y/N]`. Yes deletes it on the remote with
   `git push --no-recurse-submodules --force-with-lease=refs/heads/old-search:<commit shown> --delete origin refs/heads/old-search`
   (the lease is on the exact commit shown, which is the commit ls-remote listed; a remote
   branch someone pushed to since is kept, and one whose listed commit differs from your
   remote-tracking ref is never offered). It is never interactive, your pre-push hooks run
   (herdrmap never passes `--no-verify`), and it has 60 seconds; on a terminal, stderr
   shows `Deleting origin/old-search (up to 60s)...` first. Then the local branch goes at
   the commit it checked, as above. If the push fails, rm says why and keeps the local branch
   (`Remote branch origin/old-search kept: it moved on the remote since it was checked.`).
   No, no answer (stdin ended or not a terminal) and `--yes` keep both; with `--yes` the
   summary already says both will be kept. A stale branch with commits on no remote branch
   (a `keep: unpushed` folder removed with `--force`) is never offered
   (`Branch old-search kept: it has commits on no remote branch.`), nor one whose unpushed
   commits git could not read (`kept: git could not tell whether its commits are pushed`). This is the only
   write herdrmap makes to a remote; see decisions/0004-remote-branch-delete.md.

`--force` means: remove even with uncommitted files, unpushed commits or what git could not
read, and (with `--yes`) delete precious or unreadable ignored files without asking.
`--yes` means: do not ask "Remove this worktree?"; it never agrees to deleting precious or
unreadable ignored files on its own, and it answers No to deleting a stale remote branch
(no flag answers Yes to that).

A session with a stale branch:

```
$ herdrmap worktree rm /home/dev/acme-shop-search
Worktree:   /home/dev/acme-shop-search
Repository: acme-shop
Branch:     old-search
...
Branch old-search is stale: its remote branch origin/old-search is at 1a2b3c4d, with no commits for 45 days; after the removal you are asked whether to delete it on origin and here.
Remove this worktree? [y/N]: y
Worktree removed.
Its remote branch origin/old-search has no commits for 45 days. Delete it on origin and here? [y/N]: y
Remote branch origin/old-search deleted.
Branch old-search deleted (stale).
```

Anything git could not read (uncommitted files, unpushed commits, ignored files) is shown as
unknown and makes the folder `keep: unknown`: refused without `--force` (exit 7). A worktree whose
folder is already gone (a prune line under the `ls` table) is not removed: herdrmap says so and suggests
`git worktree prune` in its repository (exit 11).

When the host cannot be read, removal is refused (exit 3): herdrmap cannot check for live
sessions.

On page cards, a session in a worktree gets a badge "<branch> · N uncommitted" (amber) or
"<branch> · clean" (its `label`, with the branch as `short` and the rest as `detail`); a long
branch is shortened with "…" and the count stays visible.

Cost: with the plugin on, `map`, `show` and `page` also run a few git reads per repository
holding a session and a `git status` per worktree holding one (in parallel). The page asks
every 5 seconds, so the plugin reuses what it read for 10 seconds while the set of worktrees
holding sessions stays the same; a badge may lag by that much. Disable the plugin in the
config (`"plugins": []`) to drop the cost.

## Logging

Warnings and errors go to stderr in the same short form as the CLI's own messages
(`herdrmap: warning: <message>`, control characters escaped as in text output); set `HERDRMAP_LOG_LEVEL` (for example `DEBUG` or `INFO`)
to see more. Everything, down to DEBUG, is appended to `~/.herdrmap/logs/herdrmap.log`; the
folder is created on the first record. The file rotates at about 1 MB and keeps three older
copies (`herdrmap.log.1` to `herdrmap.log.3`). If the file cannot be written (a read-only home,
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
