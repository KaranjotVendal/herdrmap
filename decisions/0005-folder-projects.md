# 0005: Projects are folders; parents are who started the work

Status: accepted

## Context

A project used to be a parent tree: the root of each chain of parents was an orchestrator, and
everything under it was its project, labelled by the root's Herdr space. That broke once
orchestrators were themselves started by one long-lived session (a "home base") that hands
work out to several repositories: every orchestrator, with all its streams, became part of the
home base's one project, so unrelated repositories collapsed into a single tree labelled after
the home base's space. Parents also went missing whenever an orchestrator restarted, since hc
only knows the terminal that started a session, while the session's own workset still names
its parent.

## Decision

- The project key is a folder. On this machine it is the main folder of the git repository a
  session's folder is in (so a worktree counts toward its repository; read from `.git`
  files, `data/git.main_folder`). Outside git, and on another machine (whose folders are
  never read), it is the sibling `<name>` of the nearest `<name>-worktrees` folder at or
  above the session's folder, else that folder. A remote folder is keyed by machine and path,
  so equal paths on two machines are two projects. The backend works the folders out
  (`herd_map`) and hands them to `project_map.map_projects` as plain data, which stays pure.
- A project's label is its folder's name; its root is its one orchestrator, else its first top
  in the host's order. Several orchestrators may share a folder.
- Parents are global: who started the work. A session's parent is the first live agent
  session among its herdrmap link (by name, then address), the host's own parent, then the
  one other live agent session named by its workset's `Parent:` line (zero or several
  matches: none). A workset edge that would close a cycle with link or host edges is skipped,
  so it never wins over them. Inside a project the tree uses only parents in that project; a session whose parent
  is elsewhere is a top of its own project's tree and keeps `parent`.
- Roles: a session the host marks as an orchestrator (hc: the label `pan.role=orchestrator`,
  known only to `data/hc.py`, exposed as `Terminal.marked_orchestrator`) is an orchestrator,
  even with a parent, unless at least one of its live children is itself marked: then it is a
  `home_base`, listed in the map's `home_bases` and in no project. Where its children work
  does not decide it: a real project orchestrator often has every stream working in another
  repository, and stays the orchestrator of its own folder's project. Unmarked: a session a
  home base started is a one-off, standalone with its parent kept (an orchestrator when it
  started sessions of its own); a session with any other parent is a stream, one with
  children and no parent an orchestrator, any other standalone. A folder is a project only
  when it holds an orchestrator or a stream; a standalone session in a project's folder is
  listed in that project (its card says who started it), and one alone in its folder is in
  the standalone list.
- The page draws one tree per project and an edge only between two cards of the same project;
  a card whose parent is elsewhere says "started by <parent>" (`Card.started_by`).

## Consequences

- Project labels change from Herdr space names to folder names, and `show <label>` follows.
  Two folders with the same name (on two machines, say) are two projects with one label, which
  `show` reports as ambiguous, listing each one's folder; the folder (`<path>`, or
  `<machine>:<path>` on another machine) is then a selector of its own.
- The JSON stays version 3: `home_bases`, `Project.folder` and `machine`, the role
  `home_base` and `Card.started_by` are additive. `depth` now counts inside a project.
- `.sessions` worksets are read before places, since their `Parent:` lines can set
  parents; the older `docs/streams` worksets are still read afterwards for streams, under
  their coordinating orchestrator's folder.
- Only hc's snapshot carries labels; on the `hc ls` fallback no session is marked, so a home
  base there shows as an orchestrator heading its own folder's project.

This replaces the tree-root grouping and space label described in the README before this
record, and refines how decisions/0001-layers.md describes `project_map.effective_parent`.
