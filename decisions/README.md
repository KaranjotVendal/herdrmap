# Decision records

Each file here records one decision about how herdrmap is built: the context, the options that
were weighed, what was chosen and what follows from it. A record is numbered in the order it
was written and has a status: proposed (open for discussion), accepted (in force) or rejected
(not taken). Rejected records stay in the folder so the reasoning is not lost, and a later
decision that changes an earlier one is a new record that names the one it replaces. A change
that breaks a rule set by an accepted record comes with a new record in the same pull request.

- 0001-layers.md: five layers, the terminal-host and attention seams.
- 0002-plugins.md: plugins through entry points; the worktree plugin.
- 0003-worktree-fetch.md: `worktree ls` fetches by default, narrowly and boundedly.
- 0004-remote-branch-delete.md: `worktree rm` deletes done branches at the checked commit and,
  when asked per branch, a stale branch on its remote.
- 0005-folder-projects.md: projects are folders; parents are who started the work (link, then
  the host's parent, then the workset's `Parent:`); home bases.
