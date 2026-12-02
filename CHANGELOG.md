# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Behaviour change: projects are grouped by folder, not by parent tree (decisions/0005). A session's folder is its git repository's main folder (a worktree counts toward its repository), else, outside git or on another machine, the sibling `<name>` of a `<name>-worktrees` folder above it, else its own folder; a folder on another machine is that machine's. A project's label is the folder's name (no longer the orchestrator's Herdr space) and its root its one orchestrator, else its first top. Parents stay global: a session whose parent is in another project is a top of its own project's tree (depth 0) and keeps `parent`; `depth` counts inside the project. A session hc labels `pan.role=orchestrator` is an orchestrator even with a parent.
- Behaviour change: a session's workset `Parent:` name now sets its parent when neither a herdrmap link nor the host names a live parent and exactly one live agent session has that name (the session itself never counts; several: no parent and one warning per run), so a stream whose orchestrator restarted is attached again. A workset parent that would close a cycle with link or host parents is skipped, so it never wins over them.
- `show` also takes a project folder as its selector (the path, or `<machine>:<path>` for a folder on another machine), tried before labels, and an ambiguous project label lists each candidate's folder. `.sessions` worksets are read before places are worked out.

- Behaviour change: `worktree rm` deletes a `done` branch also when it was squash- or rebase-merged (`git branch -d`, else `git update-ref -d` at the exact commit it checked; a branch that moved since is kept), offers per branch, every time, to delete a `stale` branch on its remote and here (`git push --force-with-lease=<branch>:<commit shown> --delete`; `--yes` and no answer mean No; decisions/0004), and `worktree ls --fetch` and rm's refresh run one read-only `git ls-remote --heads` per remote they need so `upstream_gone` is true for an upstream deleted on its remote without pruning (listings are kept in `fetches.json` so a repository skipped as recent keeps the same verdicts; a failed listing is its own line, not a failed fetch).
- Behaviour change: `worktree rm` decides by the folder verdict, read live: it refuses without `--force` (exit 7) only `keep: uncommitted`, `keep: unpushed` or `keep: unknown`, so a pushed but unmerged branch's clean folder no longer needs `--force` (its branch is kept); the summary adds the unpushed commits, the precious ignored files with their sizes and the rebuildable ones by name, and precious files, or ignored files git could not read, get their own "Delete these too? y/N" (`--yes` alone stops at exit 7; `--force` lifts that).

### Added

- Text `map` says who started a project's top session whose parent is in another place (not a home base): `under <parent>` (name, with its address when the name is shared, else address) on the project heading when every top shares that parent, else `(under <parent>)` on a line under that session's row. JSON, the page and `show` are unchanged.
- Home bases: a session labelled `pan.role=orchestrator` that started at least one other labelled orchestrator has the new role `home_base` and is in no project; the unlabelled one-off sessions it started are `standalone` (parent kept; an orchestrator when they started sessions of their own). Map JSON gains a top-level `home_bases` list (before `projects`; `map` prints a "home bases" section first; `show` finds them by address or name), and the page's graph gains `home_bases` (cards drawn before the projects). Additive: map JSON stays version 3.
- Map and show JSON projects gain `folder` (the project folder's path) and `machine` (null on this machine). Additive: version 3.
- Page cards gain `started_by`: the parent's name (else address) when the parent is not a card of the same project, drawn as a small "started by" note; graph edges now only join cards of the same project. Additive: version 3.
- Worksets are read for every live agent session on this machine with a name, first from `<main folder>/.sessions/<name>/workset.md` (the main folder is the repository's main working folder, also for a git worktree, found without running git; the session's own folder outside git), then for streams from `docs/streams` as before; map and show JSON gain `workset_parent` (the workset's `Parent:` name; it sets `parent` only as the last source, see Changed), and `show` prints it as "workset parent". Additive: map JSON stays version 3.
- `worktree ls --json` gains, per worktree, `unpushed`, `behind_trunk`, `last_commit_at`, `upstream`, `upstream_gone`, `precious_ignored` and the two verdicts `folder_verdict` (with `folder_reason`) and `branch_verdict` (with `branch_done_by`), and map's `worktree` extras gain `folder_verdict`, `branch_verdict`, `trunk` and `last_commit_at`; config keys `worktree_stale_days` and `worktree_rebuildable` tune them. Additive: worktree JSON stays version 1, map JSON stays version 3, and the text table is unchanged (`worktree rm` uses the verdicts too; see Changed). For `ls`, `map`, `show` and `page`, ignored files are read (one `git ls-files --directory` per worktree) only for worktrees that are otherwise safe, so DIRTY's `git status` and its cost are unchanged; `worktree rm` reads them for any folder it may remove.

### Fixed

- Text output can no longer be steered by session text: `map`, `show`, `worktree ls`, the
  `worktree rm` summary, CLI errors and warnings on stderr write every C0 and C1 control
  character and DEL in a visible form (`\n`, `\r`, `\t`, else `\xNN`; ESC is `\x1b`), from
  one helper, `utils/text.terminal_safe`. Every format character (category Cf: bidi
  controls, zero-width characters, U+FEFF, U+00AD), U+2028, U+2029 and the tag block
  U+E0000-U+E007F are written as `\uXXXX` (or `\UXXXXXXXX`), so text cannot reorder or hide
  itself; only the zero-width joiner U+200D is kept, since emoji sequences need it. JSON output
  is unchanged and exact.
- Text tables line up by terminal cells (East Asian wide and fullwidth characters take two, a
  character followed by U+FE0F two, an emoji ZWJ sequence two in all, combining marks none, an
  escape its length), and the name, agent and branch columns of
  `map` and the REPO, BRANCH and OWNER columns of `worktree ls` are capped at 40 cells
  (`TEXT_COLUMN_MAX_CELLS`), cut with "…" between whole characters (never inside an escape or
  an emoji sequence, never leaving a dangling joiner). A 300-character name no longer widens
  every row.
- A page whose Inbox hangs no longer waits a full read timeout on every refresh: after a
  folder read (or a by-id read) times out or cannot run, that folder (or thread) is skipped at
  once for `ATTENTION_BACKOFF_SECONDS` (60), logged at debug, then tried again, while the
  other folders and threads are read as usual; a read that completes ends its pause (only a
  pause set before its run started). An exit error or unreadable output starts no pause. A
  thread is now read by id only when every folder it was linked from was read, instead of no
  by-id reads at all after any folder read failed to run. With a hanging stand-in,
  `/graph.json` went from about 10.3 s per request to 10.4 s for the first and about 0.3 s
  after it.
- The worktree badge on page cards keeps its count visible: the branch is shortened with "…"
  and "N uncommitted" or "clean" is never cut. `Badge` gains two optional keys, `short` (the
  part the page may shorten) and `detail` (the part it keeps whole), added within JSON version
  3: `label` keeps its meaning and value ("checkout-flow · 2 uncommitted"), and older readers
  ignore the new keys. The page falls back to `label` when they are absent.
- Standalone cards show the model (and title) the host listing gave, as project cards do.
- `show` on a finished terminal with a linked thread prints `attention: not checked
  (finished)` instead of `attention: unknown`: finished terminals are never read for attention.

- The stale-fetch hint ignores an empty `FETCH_HEAD`: git truncates it when a fetch starts,
  so a failed fetch no longer counts as a recent one.
- A stream linked to an Inbox thread that belongs to another Inbox project now gets its
  attention and "Needs you": after the one `read_thread` per project folder, each linked
  thread those listings lack is read by id (`{"thread_id", "asked_by": "anyone", "limit": 1}`;
  its `open_questions` covers the whole thread whatever the limit), in parallel on the same
  workers. The by-id reads share one deadline (one timeout), and none starts after one has
  timed out or could not run. Its open entries are counted as the listing's `questions.open`
  and `questions.actions` are. A failed read warns once as before; a thread id the Inbox does
  not know stays unknown, logged at debug only. When a folder read could not run at all
  (missing program, timeout, OS error), no by-id reads are made for that run.
- A thread whose only open item is an action item now shows `open_action` ("needs you (1
  action)") instead of an open question: `Attention.open_questions` (and JSON
  `attention.open_questions`) now excludes action items, on both read paths. A listing row
  with more actions than open items counts no open questions (logged at debug).
- The JSON version is now 3 (`map`, `show`, `link`, `unlink`, `start` and the page's
  `/graph.json`): `attention.open_questions` excludes action items, and `link`'s `parent` is
  null when only `--thread` was given. `worktree ls --json` stays at its own version 1.

### Changed

- `worktree ls` has a new text table: REPO, BRANCH, OWNER, DIRTY, UNPUSHED, VS TRUNK (`+3 -120`), LAST COMMIT (`4d`, `3mo`), FOLDER (`safe`, `ask`, `in use`, `keep: <reason>`), STATE (`done`, `done (squash)`, `open`, `stale`, `unknown`), SIZE (only with `--size`) and PATH (the main folder's marked `(main folder)`); AHEAD and MERGED leave the table. Gone folders are no longer rows but one line per repository naming them by folder name with the `git worktree prune` command. New repeatable filters `--folder safe|ask|keep|in-use` and `--state done|open|stale|unknown` apply to the table and `--json` (AND with each other and `--orphans`; with either filter, gone folders are left out of the JSON too, so both list the same worktrees). The JSON document is unchanged (version 1, same keys and values); the text table is for people (its cells hold spaces), so scripts should use `--json`.
- Behaviour change: `worktree ls` no longer fetches by default (`--fetch`, or `"worktree_fetch": true`, now default false, turns it on) and prints a freshness line per repository last checked against its remote over an hour ago or never; `worktree rm` refreshes its own repository first (`--no-fetch` skips it; a failed refresh is one stderr line and it decides on local data); `rm` plans first and fetches only when the removal could go ahead.
- The worktree add-on is faster, with the same output (`map` JSON stays version 3, `worktree`
  JSON version 1): git is read once per repository instead of once per worktree where it can
  be (worktree list, refs, ahead counts), folders are matched to repositories from `.git`
  files, and merge bases, ancestry, ahead counts and squash verdicts are cached by commit in
  `~/.herdrmap/cache/commit_facts.json`; uncommitted files and `worktree rm` are always read
  live.
- Building the map is faster, with the same output (JSON stays version 3): each session
  folder's git branch read and folder check run concurrently (`GIT_READ_WORKERS`, 8), one
  read per distinct folder, while the Inbox attention lookup runs at the same time instead of
  after; `map`, `show` and the page all gain.
- The JSON shape is documented as a public contract: changes are additive within a version,
  and a version bump is announced here.
- `worktree rm` writes git's messages and its own failure messages terminal-safe too.
- Log warnings on stderr use the CLI's short form, `herdrmap: warning: <message>`, instead of
  the log file's long format; the log file keeps its full format.
- A card's full title shows on hover, with its address and Inbox thread.

- The page no longer scales a wide project down to fit the window (cards became unreadable and
  the last one was cut off). Cards are always full size; a card's children wrap onto as many
  rows under it as the width needs, at every depth, and the page scrolls down instead. Children
  without children of their own come first, then the HEADs with theirs. Lines run along the
  gaps between rows and down a gutter on the left, so they still reach the right cards, and the
  layout is redone when the width changes (a window resize or a scrollbar appearing).

- `herdrmap link <session> --thread msg_...` works without `--to`: it records only the
  thread (`herdrmap.inbox-thread` and the marker), keeps any `herdrmap.parent` and
  `herdrmap.parent-name`, and prints `"parent": null` in its JSON. This links an
  orchestrator to its own thread; `map`, `show` and the page then read it (a linked thread
  wins over the workset for any session). `link` with neither `--to` nor `--thread` is a
  usage error (exit 2). `TerminalHost.set_links` is unchanged: a `None` parent already left
  the parent links as they were.

- `herdrmap start` passes hc's `--outlive-parent`, so a stream keeps running when its
  orchestrator's program ends; `--end-with-orchestrator` keeps the old behaviour. Start JSON
  gains `outlives_orchestrator` (an added key). `TerminalHost.start` gains
  `outlive_parent` (default True).
- `link` and `start` also record the orchestrator's name in a new label,
  `herdrmap.parent-name` (`acme-lead`, or `build-box/box-lead` on another machine), when
  exactly one live terminal on its machine has that name and the name picks it out as a
  selector (`start`: not when the stream has the same name); `herdrmap.parent` keeps the
  address, as before. The name wins while it matches the one live agent session with that name
  on that machine (never the linked session itself), so a stream stays under an orchestrator
  restarted under a new address; otherwise the address applies as before, and an address is
  never read as a name. Several live agent sessions with the name: ignored, warned once per
  run. Re-linking without a name and `unlink` remove the name label. `map`, `show` and the
  page still show the resolved address. `TerminalHost.set_links` and `start` gain
  `parent_name`; `Terminal` gains `linked_parent_name` and `linked_parent_candidates`.

- `worktree ls` finds squash and rebase merges without `--check-prs`: a branch whose whole
  change since the merge base has exactly the patch-id of one default-branch commit since then
  is `squashed` (`merged_by: "squash"`), one whose every commit does is `rebased`
  (`"rebase"`), and one that changes nothing since the merge base is `yes (empty)`
  (`"no_changes"`). Up to 2000 default-branch commits are compared; past that, or when git
  fails, MERGED is `?`, not `no`. Patch-ids are cached by commit in
  `~/.herdrmap/cache/patch_ids.json`. `worktree rm` treats such a worktree as safe without
  `--force`, shows `merged (squashed) into <ref>` and keeps the branch. Diffs are read with
  `git diff-tree` and pinned options, so user diff settings cannot change the ids; a change
  without a patch-id makes MERGED `?`.
- `worktree rm` keeps the branch, with "git does not see it as merged", whenever `git branch -d`
  would refuse it (not merged into its upstream, else HEAD), whatever counted it as merged
  (squash, rebase, pull request, or a merge only on the remote). Never `-D`.
- `worktree ls` compares each worktree with the newest of the default branch's refs (the local
  branch's upstream remote, origin, the local branch), so a stale local `main` no longer counts;
  when they have diverged, merged into any counts. A ref sharing no history with origin's (an
  upstream remote holding an unrelated project) is left out. JSON gains `compared_to` and
  `merged_into`.
- `worktree ls` prints a hint per repository not fetched for 7 days (or never) and per
  repository with worktree folders that are gone (the fetch time is the newest `FETCH_HEAD` of
  the repository and its worktrees), each naming the git command to run; JSON gains
  `last_fetched` and `has_remote`. `worktree ls --json` stays version 1 (additive only).
- The worktree plugin also scans the Herdr app's worktree folder (`worktrees.directory` in its
  settings, else `~/.herdr/worktrees`); config keys `scan_app_worktree_folder` and
  `app_worktree_folder` turn it off or override it.
- All of the worktree plugin's git reads run with `--no-optional-locks`.
- `sizes.json` and `patch_ids.json` are written to a unique temporary file and renamed into
  place.

- The JSON version is now 2 (map, show, link, unlink, start and `/graph.json`): `needs_you`
  also covers blocked and error agents, `agent` can name the foreground agent, and `role`
  has the value `view`. `worktree ls --json` keeps its own version 1.
- The hc adapter reads every terminal from the first line of `hc events --json` (a snapshot
  with labels, command line, foreground program and title, remote machines included), then
  stops the command (killed and reaped on every path, 5 second limit). Links come from the
  snapshot's labels, so reading no longer needs the `herdrmap.linked=1` marker (link still
  writes it), and the page's titles and models need no `hc get` per session. When the
  snapshot cannot be read, herdrmap warns once and falls back to `hc ls --all --json`, the
  marker listing and `hc get` as before. A snapshot read that timed out, could not start or
  printed no snapshot is not retried by the same run; a helper that keeps the output open
  cannot hang the read.
- A terminal whose foreground program is a known agent counts as an agent session even when hc
  lists it as a shell with no status (a resumed `claude --resume`), including an agent run
  through `node` or `bun`; its `agent` shows that agent whenever hc names a program that is not
  a known agent.
- View tabs (label `view-of=<stream>`, or a foreground `hc attach <terminal>`) are never
  sessions: role `view`, never a stream, standalone or parent; listed under `other` with
  `--all` as `view of <stream>`.
- The workset's Inbox thread is the first `msg_` id on the first line labelled "Inbox thread"
  (`Inbox thread: ...`, `- Inbox thread owned: ...`, `**Inbox thread:** ...`), else on the
  first line that mentions "Inbox thread" (any case), wherever the id sits on that line.
- "Needs you" on the page also covers an agent that says `blocked` or `error`; the card's
  status gains `reason` (`blocked`, `error`, `open_question`, `open_action`) and the pill
  names it.
- Plannotator read failures warn once per run (later ones go to the log at debug).

### Added

- `worktree ls` works out each repository's trunk (the `worktree_trunks` setting, else the
  remote-tracking branch most local branches track under another name, else the default
  branch), names one that is not the default branch in a line under the table, and fetches it
  with `--fetch` and in `rm`'s refresh (in its own fetch; a trunk deleted on the remote is
  not a failure). Worktree JSON gains `trunk`, `trunk_source`,
  `trunk_compared_to` and `ahead_of_trunk`; additive, it stays version 1 and every existing
  key keeps comparing with the default branch.
- `map` and `show` take `--no-extras`, which skips plugin contributions for the run (no
  plugin's `contribute` is called), so a caller that needs only sessions and projects gets the
  map without the worktree scan. Additive: every session keeps its `extras` key, empty, and
  the JSON stays version 3. Plugin commands still load.
- `worktree ls` fetches each repository before reading merges, so squash merges made on the
  remote since the last fetch are found. Only the default branch, only from the remotes it is
  compared with (`git --git-dir <repo> fetch --no-tags --no-recurse-submodules --no-prune
  --no-write-fetch-head --no-auto-maintenance --no-write-commit-graph --refmap= <remote>
  +refs/heads/<default>:refs/remotes/<remote>/<default>`); repositories without a remote or a
  remote-tracking default branch are skipped. Never interactive (`GIT_TERMINAL_PROMPT=0`, an
  empty `GIT_ASKPASS`, no `SSH_ASKPASS`, `GCM_INTERACTIVE=never`, ssh in batch mode with a
  10 second connect timeout; a user's `GIT_SSH_COMMAND` or `core.sshCommand` is kept, with
  `-o BatchMode=yes` added only to a plain ssh command). Six at a time, 20 seconds each, 60
  for the phase; a fetch past its time is killed with its children and reported. A failed
  fetch prints `<repo>: fetch failed (<reason>); showing what git already knew` under the
  table; JSON gains `fetched` and `fetch_error` (still version 1). `--no-fetch` and the
  config key `worktree_fetch` (default true) turn it off; `--fetch` overrides the setting.
  herdrmap never writes `FETCH_HEAD`; it records its successful fetches in
  `~/.herdrmap/cache/fetches.json`, and the last fetch (the stale-fetch hint, JSON
  `last_fetched`) is the newest of that and the non-empty `FETCH_HEAD` files. A repository
  last fetched under 15 minutes ago is not fetched again, also with `--fetch` (JSON
  `fetch_skipped: "recent"`, `fetched` null). Failure reasons: `authentication` (remote
  phrases only), `network`, `ref locked (another git process is using it)`, a timeout with
  the time the fetch had, or git's first fatal line. While fetching, one progress line
  (counting the repositories due a fetch) goes to stderr when it is a terminal. A fetch that
  ends on its own is never signalled. `map`, `show`, the page and
  `worktree rm` never fetch. See decisions/0003-worktree-fetch.md.

- `map` and `show` read Inbox attention like the page (`--attention`, `HERDRMAP_ATTENTION`;
  one read per map, failures degrade with one warning). The text map marks sessions that need
  you after their state; `show` prints the session's Inbox thread, its attention and why it
  needs you. Session JSON gains `attention`, `needs_you`, `view_of` and `folder_problem`
  (see the version 2 note above).
- `map` and `show` (only) warn on stderr for a live agent session whose local folder is gone
  or is no longer in a git work tree (`folder_problem`: `missing`, `not_a_work_tree`; other
  git failures are unknown), one read-only check per folder.
- `Terminal` gains `labels`, `foreground_argv`, `view_of` and `details` (title and model when
  the listing has them; `describe_terminals` is asked only for the rest); `BranchReader`
  gains `folder_problem`.

- `herdrmap link <session> --to <orchestrator> [--thread msg_...]`, `herdrmap unlink <session>`
  and `herdrmap start <name> --under <orchestrator> [--cwd DIR] [--thread msg_...] -- <command>`.
  Links are hc labels (`herdrmap.parent`, `herdrmap.inbox-thread`, marker `herdrmap.linked=1`)
  and win over hc's own parent while the linked orchestrator is a live agent session (a stale
  link falls back); a linked thread comes before the workset line. Re-linking without
  `--thread` keeps the stored thread; unlink refuses when hc's parent would close a cycle. Exit codes:
  12 host write failed, 13 refused (cycle, or not a live agent session).
- `TerminalHost` gains `set_links`, `clear_links` and `start` (hc: `hc label`, `hc run --bg`).

- `herdrmap map [--json] [--all]`: projects (an orchestrator and its streams), standalone agent
  sessions, and with `--all` the other terminals; JSON with a `version` key.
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
  map and show JSON, keyed by plugin name; additive), card badges and its own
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
