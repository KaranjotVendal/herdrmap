# 0004: worktree rm may delete a stale branch on its remote, when asked

Status: accepted

## Context

`herdrmap worktree rm` judges each worktree's branch (the worktree verdicts design): `done`
when it is merged into the trunk or the default branch by any route, `stale` when it is not
done, its own remote branch exists and its newest commit is older than
`worktree_stale_days`. Until now rm deleted a branch only with `git branch -d`, which
refuses a squash or rebase merge, and it never wrote to a remote. A stale branch's remote
copy stayed on the remote for ever unless someone deleted it by hand, and a squash-merged
branch stayed here after its folder went. The owner decided on 11-30 that rm should finish
both jobs: delete a done branch here, and offer to delete a stale branch on its remote and
here.

## Decision

- A done branch (not the trunk, not the default branch, not checked out in another
  worktree) is deleted here after its folder is removed: `git branch -d` first; when git
  refuses (a squash, a rebase, no changes of its own, a merge only on the remote), with
  `git update-ref -d refs/heads/<branch> <commit>` naming the exact commit herdrmap checked.
  A branch that moved since the check is never deleted: herdrmap reads it again first, and
  update-ref fails on its own if it moves in between ("kept: it moved since it was checked").
- A stale branch's remote delete is the only write herdrmap makes to a remote. rm asks per
  branch, every time, only after the folder was removed:
  "Its remote branch origin/x has no commits for 45 days. Delete it on origin and here? [y/N]".
  The summary shows the commit the remote branch is at. Yes runs
  `git push --no-recurse-submodules --force-with-lease=refs/heads/<branch>:<commit shown> --delete <remote> refs/heads/<branch>`:
  the lease names the exact commit shown (the commit ls-remote listed, which must agree with
  the remote-tracking ref: a branch whose listed commit differs is never offered), so a
  remote branch someone pushed to since is never deleted. It runs never interactive (the
  fetch's environment) with its own 60 second limit (`DELETE_TIMEOUT_SECONDS`), and on a
  terminal stderr shows `Deleting origin/x (up to 60s)...` first.
- The owner's git hooks run: the push never passes `--no-verify`. A pre-push hook is the
  owner's policy for what may leave the machine, and a delete is a push like any other;
  herdrmap does not get to bypass it. Hooks can take time (some run checks or ask a
  server), which is why the delete has a longer limit than a fetch; a hook that refuses
  is reported like any other failed push and the local branch is kept. Then the local branch goes, at the commit herdrmap checked, as for a done
  branch. A failed push is reported and the local branch is kept.
- `--yes` answers No to this question, and the summary then says both are kept; no flag and
  no setting answers Yes. No answer (stdin
  ends, or is not a terminal and holds none) is No. There is no automatic path: `ls`,
  `map`, `show`, `page` and a plain listing never delete anything on a remote.
- Tests delete only on bare remotes under pytest's `tmp_path`.

## Options considered

- Keep `git branch -d` only. Safe, but every squash-merged branch outlives its folder, and
  the person runs `git branch -D` by hand, which checks nothing.
- `git branch -D` for a done branch. Deletes whatever the branch points at when it runs, so
  a commit made after the check would go with it; rejected in favour of update-ref at the
  checked commit.
- Delete a stale remote branch automatically, or with `--yes`. A remote branch is shared:
  someone else may still need it, so the person decides for each branch, every time.
- Delete only the remote branch and keep the local one. The owner chose both (11-30): a
  stale branch that is gone from the remote has nothing left to compare with.

## Consequences

- The worktree plugin now writes in three places: the narrow fetch (`worktree ls --fetch`,
  rm's refresh), rm's local removal (`git worktree remove`, `git branch -d`,
  `git update-ref -d` at the checked commit), and rm's asked remote delete
  (`git push --delete` with the lease). Every network command runs from `fetch.py`.
- `git update-ref -d` leaves the branch's `branch.<name>.*` settings in the config (`git
  branch -d` removes them); they are harmless, though a new branch of the same name would
  pick up the old upstream.
- See decisions/0003-worktree-fetch.md for the read (`git ls-remote --heads`) that tells
  rm a remote branch is already gone, so it is never offered.
