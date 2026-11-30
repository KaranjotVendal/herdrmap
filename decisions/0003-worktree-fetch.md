# 0003: worktree ls fetches by default, narrowly

Status: accepted

## Context

`herdrmap worktree ls` decides whether a branch is merged by comparing it with the default
branch's remote-tracking ref. That ref is only as fresh as the last fetch: a pull request
squash-merged on the remote since then shows as `no`, and the worktree is not offered as an
orphan. The stale-fetch hint told the person to run `git fetch` themselves, which they rarely
did. Until now every git call in the plugin only read; a fetch is a network call and a write
to the repository (a remote-tracking ref and FETCH_HEAD).

## Decision

- The owner chose fetch-by-default: `worktree ls` fetches each scanned repository once
  (keyed by its common dir) before reading merges. It is the only command that fetches;
  `map`, `show`, the page's plugin contributions (badges) and `worktree rm` never do.
- Narrow: only the remotes the default branch is compared with (the local default branch's
  upstream remote and origin, when their remote-tracking branch exists and shares history),
  and only the default branch, into its remote-tracking ref:
  `--no-tags --no-recurse-submodules --no-prune --no-write-fetch-head --no-auto-maintenance
  --no-write-commit-graph --refmap= <remote> +refs/heads/<default>:refs/remotes/<remote>/<default>`.
  No tags, no prune, no other branch, no maintenance; local branches, the index and working
  trees are never touched. Repositories without a remote or a remote-tracking default branch
  are skipped.
- FETCH_HEAD is the user's: herdrmap never writes it (git would empty it even when a fetch
  fails). herdrmap records each successful fetch's time in `~/.herdrmap/cache/fetches.json`
  (by common dir, written atomically), and the last fetch is the newest of that and the
  non-empty FETCH_HEAD files of the repository and its worktrees. That also works with
  `fetch.writeFetchHEAD=false`.
- Skips a recent fetch: a repository last fetched (as above) less than 15 minutes ago
  (`FETCH_FRESH_SECONDS`) is not fetched again (JSON `fetch_skipped: "recent"`), also with
  `--fetch`, so repeated runs stay fast. There is no `--refetch`; `git fetch` is there.
- Non-interactive: `GIT_TERMINAL_PROMPT=0`, an empty `GIT_ASKPASS`, no `SSH_ASKPASS`,
  `GCM_INTERACTIVE=never`, no stdin and no controlling terminal, and ssh in batch mode
  (`ssh -o BatchMode=yes -o ConnectTimeout=10`, or the user's own ssh command with
  `-o BatchMode=yes` added only when that is safe). A repository that needs credentials fails
  at once and is reported, never hangs.
- Bounded: 6 fetches at a time, 20 seconds per repository, 60 seconds for the phase (counted
  from its start, including the reads that decide what to fetch; a local read already running
  at the deadline can add up to its own 10 second timeout). After the deadline no fetch
  starts and the running ones are killed with their process group; a fetch that ends on its
  own is never signalled, so helpers it leaves on purpose stay. Only a repository that would
  have been fetched is reported as not started. A failed fetch is reported under the table and in the
  JSON (`fetched`, `fetch_error`), and the listing shows what git already knew.
- Opt-outs: `--no-fetch` for one run, `"worktree_fetch": false` in the config as the default
  (`--fetch` then fetches anyway); the flag wins over the setting.

- Concurrent fetches: a session's own fetch running at the same moment may make herdrmap's
  fail briefly on the remote-tracking ref's lock. herdrmap reports that as "ref locked
  (another git process is using it)" and does not retry; the session's fetch is unaffected.

## Options considered

- Never fetch, only hint. Read-only and fast, but squash merges on the remote go unseen; this
  was the behaviour before, and it is what `--no-fetch` keeps.
- A plain `git fetch` (all remotes, tags, configured prune). Simple, but it touches far more
  than the comparison needs and runs whatever the user's fetch settings say; rejected.
- An opt-in `--fetch`. Safe, but the stale answer stays the default; the owner rejected it.
- Fetch by default, narrow and bounded, with opt-outs. Chosen.

## Consequences

- `worktree ls` takes longer when repositories are due a fetch (up to 60 seconds; a progress
  line on stderr when it is a terminal), and fast again within 15 minutes.
- The worktree plugin now writes in two places: `worktree rm` (`git worktree remove`,
  `git branch -d`) and the fetch in `worktree ls` (`fetch.py`). Tests fetch only from bare
  remotes under pytest's `tmp_path`.
- Patch-ids are cached by commit, so a fetch that moves the remote-tracking ref leaves the
  squash cache valid. The same holds for the commit fact cache
  (`~/.herdrmap/cache/commit_facts.json`: merge bases, ancestry, ahead counts and squash
  verdicts, by commit): a moved ref is a new key, never a stale entry. `worktree rm` does not
  use it.

## Amended 2026-11-30

The owner changed the default: `worktree ls` no longer fetches unless asked.

- Why: fetching by default made every listing wait on the network (up to 60 seconds) and
  write to the repositories, even when the person only wanted to look. Stale data only
  matters at `worktree rm`, where a branch merged on the remote would otherwise be refused
  as unmerged, and `rm` now refreshes its own repository before it decides.
- `worktree ls` fetches on request: `--fetch`, or `"worktree_fetch": true` in the config
  (the setting keeps working; its default is now false, and the flag still wins). Without a
  fetch it reads offline and prints, per repository with a remote last fetched more than an
  hour ago (`STALE_CHECK_SECONDS`) or never, one line such as
  `acme-shop: checked against origin/main 3h ago (run herdrmap worktree ls --fetch)`. The age
  is the newer of herdrmap's fetch record and the repository's non-empty `FETCH_HEAD` files
  (read only); the ref is named only when the time is herdrmap's own fetch (else "last
  fetched 3h ago"), and the advice is a plain `git fetch` when the default branch is not
  compared with a remote-tracking ref, so following it always clears the line. The JSON is
  unchanged.
- `worktree rm` refreshes first: it plans from local data, and when the plan is refused
  whatever the remote says (main worktree, live session, folder gone, not a worktree) it stops
  without fetching. Otherwise it fetches that one repository only (a progress line on stderr
  when it is a terminal), with the same narrow command and non-interactive environment: the default
  branch from the remotes `ls` would fetch, then the worktree branch's own upstream when it
  has one (an upstream branch gone from the remote is not a failure). It has the same 20
  second limit, ignores the 15-minute skip, and records a successful fetch in the fetch record.
  If it fails or times out, one line goes to stderr
  (`could not refresh acme-shop from origin: <reason>; deciding on local data`) and the
  removal goes on as before. `rm --no-fetch` skips the refresh for offline use. The plan is
  then read again, live, from the refreshed refs.
- The plugin still writes to repositories in two places only: `worktree rm` (its refresh,
  `git worktree remove`, `git branch -d`) and `worktree ls` with `--fetch` or the setting.
  Every fetch runs from `fetch.py`.

## Amended 2026-11-30: trunk

- A repository's trunk (task 2 of the worktree verdicts design: `worktree_trunks`, else the
  branch most local branches track, else the default branch) is fetched too when it is not
  the default branch: `+refs/heads/<trunk>:refs/remotes/<remote>/<trunk>`, in its own
  narrow fetch with the same flags after the default branch's, from the trunk's remotes (the
  same candidates as the default branch's, plus the remote a configured `<remote>/<branch>`
  names). Its own fetch so that a trunk deleted on the remote cannot fail the default
  branch's: that is not a failure (as for rm's upstream), and the fetch is recorded once the
  default branch succeeded. This holds for `worktree ls --fetch` and for `worktree rm`'s
  refresh. Nothing else changes: still no tags, no prune, no other branch.

## Amended 2026-11-30: ls-remote

- `worktree ls --fetch` and `worktree rm`'s refresh run one read-only
  `git ls-remote --heads <remote>` per remote the run needs: the default branch's and the
  trunk's remotes, plus (ls) the remotes that branches with worktrees track, or (rm) the
  removed branch's upstream remote. They run after the fetches succeed, with the same
  non-interactive environment and limits (for `ls` inside the same 20 second repository
  limit and 60 second phase). The listing writes nothing to the repository and prunes
  nothing.
- An upstream whose branch is not in its remote's heads is gone (JSON `upstream_gone`), and
  such a branch is not stale, even while its remote-tracking ref is still here. A branch
  whose own remote branch is listed at another commit than its remote-tracking ref (it moved
  since it was fetched) is not stale either, and the listed commit is the one rm shows and
  leases on.
- Verdicts must not flip between runs, so each successful listing is kept with herdrmap's
  fetch times in `~/.herdrmap/cache/fetches.json` (an additive "listed" section, by
  repository and remote, with its time; the file stays version 1). A repository is skipped
  as recent only when its fetch and every listing it needs are less than 15 minutes old,
  and a skipped repository is judged by the recorded listing. A recent fetch whose listing
  is old, missing or failed is listed again without fetching.
- A failed listing does not fail the fetch (`fetched` stays true): it is its own line,
  `acme-shop: could not list branches on origin: <reason>; gone branches may show as
  present` (under the `ls` table, text only; on stderr for rm), and that remote falls back
  to git's own `[gone]` marker. Without a fetch, git's marker decides, as before.
- The remote delete rm may make for a stale branch is decision 0004.
