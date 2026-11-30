from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    # Documented in README.md. The codes avoid 1 (an unexpected Python error) and 2 (Typer's
    # usage errors, such as a bad option or an unknown --host). Plugins use the same codes.
    OK = 0
    HOST_FAILED = 3
    NOT_FOUND = 4
    AMBIGUOUS = 5
    PORT_UNAVAILABLE = 6
    # `herdrmap worktree rm`: the folder is keep (uncommitted, unpushed or unknown) and no
    # --force, or it holds precious ignored files and --yes came without --force.
    UNSAFE_WITHOUT_FORCE = 7
    # `herdrmap worktree rm`: a live session is inside it, or it is the main worktree.
    ALWAYS_REFUSED = 8
    # `herdrmap worktree rm`: the person answered no at the prompt; nothing was removed.
    DECLINED = 9
    # `herdrmap worktree rm`: git could not remove the worktree.
    GIT_FAILED = 10
    # `herdrmap worktree rm`: its folder is already gone; `git worktree prune` tidies git's record.
    ALREADY_GONE = 11
    # `herdrmap link`, `unlink`, `start`: the host refused or failed the change.
    HOST_WRITE_FAILED = 12
    # `herdrmap link` and `start`: it would form a cycle, or a side is not a live agent session.
    LINK_REFUSED = 13
