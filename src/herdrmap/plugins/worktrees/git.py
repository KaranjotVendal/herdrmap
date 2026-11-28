from __future__ import annotations

import subprocess
from pathlib import Path

from herdrmap.plugins.worktrees.models import DefaultBranch, GitWorktree
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_GIT = "git"
_READ_TIMEOUT_SECONDS = 10.0
_WRITE_TIMEOUT_SECONDS = 60.0
_LOCAL_BRANCH_PREFIX = "refs/heads/"
_REMOTES_PREFIX = "refs/remotes/"
_ORIGIN = "origin"
_REMOTE_HEAD = "refs/remotes/origin/HEAD"
_FALLBACK_DEFAULT_BRANCHES = ("main", "master")
# Reading a whole branch diff or a base's patches can take longer than a plain read.
_PATCH_TIMEOUT_SECONDS = 60.0
# The same plumbing diff options for a branch's whole change and for each commit, pinned so
# the user's diff settings cannot change the patch-ids: no colour, no rename detection, no
# external diff or text conversion, fixed prefixes, context and algorithm.
_PATCH_OPTIONS = [
    "-p",
    "--no-color",
    "--no-renames",
    "--no-ext-diff",
    "--no-textconv",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-U3",
    "--diff-algorithm=myers",
]
# A change that git shows but `git patch-id` gives no id for (only a mode or binary change):
# it can match nothing, so a branch with one is unknown, never "no".
UNIDENTIFIABLE_PATCH_ID = "unidentifiable"
_FETCH_HEAD = "FETCH_HEAD"
_WORKTREES_FOLDER = "worktrees"
_COMMIT_LINE_LENGTHS = frozenset({40, 64})
_HEX_DIGITS = frozenset("0123456789abcdef")
# `git status --porcelain -z` marks a renamed or copied entry with R or C; its old path
# follows as the next NUL-separated field.
_RENAME_STATUS_LETTERS = frozenset("RC")


def _run(
    args: list[str], *, timeout: float = _READ_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    command = [_GIT, *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning(f"git timed out after {timeout}s: {' '.join(command)}")
        return None
    except OSError as e:
        logger.warning(f"git failed to run: {e}")
        return None


def _run_bytes(
    args: list[str], stdin: bytes, *, timeout: float = _PATCH_TIMEOUT_SECONDS
) -> bytes | None:
    # A read whose input or output may be large or not text (a diff); None on any failure.
    command = [_GIT, *args]
    try:
        completed = subprocess.run(
            command, input=stdin, capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"git timed out after {timeout}s: {' '.join(command)}")
        return None
    except OSError as e:
        logger.warning(f"git failed to run: {e}")
        return None
    if completed.returncode != 0:
        logger.debug(f"git exited with code {completed.returncode}: {' '.join(command)}")
        return None
    return completed.stdout


def _output(args: list[str]) -> str | None:
    completed = _run(args)
    if completed is None or completed.returncode != 0:
        return None
    return completed.stdout


def _repository(common_dir: Path) -> list[str]:
    return ["--git-dir", str(common_dir)]


def top_level(folder: Path) -> Path | None:
    # The root of the checkout holding `folder`; None outside a repository.
    output = _output(["-C", str(folder), "rev-parse", "--show-toplevel"])
    return Path(output.strip()).resolve() if output and output.strip() else None


def common_dir(folder: Path) -> Path | None:
    # The repository's shared .git folder, the same for all its worktrees.
    output = _output(["-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"])
    return Path(output.strip()).resolve() if output and output.strip() else None


def worktrees_from_porcelain(listing: str) -> list[GitWorktree]:
    # `git worktree list --porcelain`: blank-line separated records; the first is the main
    # worktree. Bare entries have no checkout and are left out.
    worktrees: list[GitWorktree] = []
    for position, record in enumerate(block for block in listing.split("\n\n") if block.strip()):
        fields: dict[str, str] = {}
        for line in record.splitlines():
            key, _separator, value = line.partition(" ")
            fields[key] = value
        if "worktree" not in fields or "bare" in fields:
            continue
        path = Path(fields["worktree"])
        branch = fields.get("branch")
        worktrees.append(
            GitWorktree(
                path=path.resolve(),
                head=fields.get("HEAD"),
                branch=branch.removeprefix(_LOCAL_BRANCH_PREFIX) if branch else None,
                is_main=position == 0,
                missing="prunable" in fields or not path.is_dir(),
            )
        )
    return worktrees


def list_worktrees(common: Path) -> list[GitWorktree]:
    output = _output([*_read_repository(common), "worktree", "list", "--porcelain"])
    return worktrees_from_porcelain(output) if output is not None else []


def _status(path: Path, untracked_mode: str) -> list[str] | None:
    # `git status` entries as porcelain lines ("?? notes.txt"); ignored files are left out.
    # Read without taking git's optional locks, so a session working there is never blocked.
    output = _output(
        [
            "--no-optional-locks",
            "-C",
            str(path),
            "status",
            "--porcelain=v1",
            f"--untracked-files={untracked_mode}",
            "-z",
        ]
    )
    if output is None:
        return None
    return _porcelain_entries(output)


def uncommitted_files(path: Path) -> list[str] | None:
    # Every changed and untracked file, each on its own line (for `worktree rm`'s listing).
    # None when git cannot tell.
    return _status(path, "all")


def uncommitted_count(path: Path) -> int | None:
    # How many entries `git status` shows, an untracked folder counting once: cheaper than
    # listing every file, and zero exactly when uncommitted_files is empty. None when git
    # cannot tell.
    entries = _status(path, "normal")
    return len(entries) if entries is not None else None


def _porcelain_entries(output: str) -> list[str]:
    fields = output.split("\0")
    entries: list[str] = []
    field_index = 0
    while field_index < len(fields):
        entry = fields[field_index]
        field_index += 1
        if len(entry) < 4:
            continue
        entries.append(entry)
        if _RENAME_STATUS_LETTERS.intersection(entry[:2]):
            field_index += 1
    return entries


def _read_repository(common: Path) -> list[str]:
    # Reads never take git's optional locks, so a session working there is never blocked.
    return ["--no-optional-locks", *_repository(common)]


def _ref_tips(common: Path, refs: list[str]) -> dict[str, str] | None:
    # The commit each of `refs` points at, for those that exist.
    output = _output(
        [*_read_repository(common), "for-each-ref", "--format=%(objectname) %(refname)", *refs]
    )
    if output is None:
        return None
    tips: dict[str, str] = {}
    for line in output.splitlines():
        commit, _separator, ref = line.partition(" ")
        if ref in refs:
            tips[ref] = commit
    return tips


def remotes(common: Path) -> list[str] | None:
    output = _output([*_read_repository(common), "remote"])
    return [line for line in output.splitlines() if line] if output is not None else None


def _upstream_remote(common: Path, branch: str, known_remotes: list[str]) -> str | None:
    # The remote the local branch is set to pull from, when it is one of the repository's.
    output = _output([*_read_repository(common), "config", "--get", f"branch.{branch}.remote"])
    remote = output.strip() if output else ""
    return remote if remote in known_remotes else None


def short_ref(ref: str) -> str:
    # "refs/heads/main" -> "main", "refs/remotes/origin/main" -> "origin/main".
    return ref.removeprefix(_LOCAL_BRANCH_PREFIX).removeprefix(_REMOTES_PREFIX)


def _newest_refs(common: Path, tips: dict[str, str]) -> list[str]:
    # The refs (in preference order) that no other one contains: when one is an ancestor of
    # another, only the descendant is kept; refs at the same commit count once.
    kept: list[str] = []
    for ref, commit in tips.items():
        if any(tips[other] == commit for other in kept):
            continue
        others = [other for other in tips if tips[other] != commit]
        if any(is_ancestor(common, commit, tips[other]) for other in others):
            continue
        kept.append(ref)
    return kept


def _related_refs(
    common: Path, tips: dict[str, str], name: str
) -> tuple[dict[str, str], dict[str, str]]:
    # The candidates that share history with the anchor: origin's remote-tracking branch when
    # it exists, else the local branch, else the first candidate. An upstream remote (or a
    # local branch tracking one) that holds an unrelated project is dropped, so the
    # comparison never names an unrelated ref. A merge base git cannot read keeps the ref.
    origin_ref = f"{_REMOTES_PREFIX}{_ORIGIN}/{name}"
    local_ref = branch_ref(name)
    # Returns (related, unrelated).
    anchor = next(ref for ref in (origin_ref, local_ref, *tips) if ref in tips)
    related: dict[str, str] = {}
    unrelated: dict[str, str] = {}
    for ref, commit in tips.items():
        shares_history = ref == anchor or merge_base(common, commit, tips[anchor]) != ""
        (related if shares_history else unrelated)[ref] = commit
    return related, unrelated


def default_branch(common: Path, known_remotes: list[str] | None = None) -> DefaultBranch | None:
    # origin/HEAD's branch, else main, else master. Its candidate refs are the remote-tracking
    # branch of the local branch's upstream remote, origin's, and the local branch, in that
    # order of preference; `refs` keeps those that exist, share history with origin's (or,
    # without it, the local branch) and that no other candidate contains (two when they have
    # diverged). The newest of the others, which hold an unrelated project, are kept in
    # `unrelated_tips`. Never fetches.
    remote_list = known_remotes if known_remotes is not None else (remotes(common) or [])
    remote_head = _output([*_read_repository(common), "symbolic-ref", "-q", _REMOTE_HEAD])
    names = (
        [remote_head.strip().removeprefix(f"{_REMOTES_PREFIX}{_ORIGIN}/")]
        if remote_head and remote_head.strip()
        else list(_FALLBACK_DEFAULT_BRANCHES)
    )
    for name in names:
        candidate_remotes = [
            remote
            for remote in (_upstream_remote(common, name, remote_list), _ORIGIN)
            if remote is not None
        ]
        candidates = list(
            dict.fromkeys(
                [
                    *(f"{_REMOTES_PREFIX}{remote}/{name}" for remote in candidate_remotes),
                    branch_ref(name),
                ]
            )
        )
        tips = _ref_tips(common, candidates)
        if not tips:
            continue
        ordered, unrelated = _related_refs(
            common, {ref: tips[ref] for ref in candidates if ref in tips}, name
        )
        refs = _newest_refs(common, ordered)
        unrelated_refs = _newest_refs(common, unrelated) if unrelated else []
        return DefaultBranch(
            name=name,
            refs=refs,
            tips={ref: ordered[ref] for ref in refs},
            compared_to=short_ref(refs[0]),
            unrelated_tips={ref: unrelated[ref] for ref in unrelated_refs},
            tracking_remotes=[
                remote
                for remote in dict.fromkeys(candidate_remotes)
                if f"{_REMOTES_PREFIX}{remote}/{name}" in ordered
            ],
        )
    return None


def branch_ref(branch: str) -> str:
    # The full ref of a local branch, so a tag with the same name is never read instead.
    return f"{_LOCAL_BRANCH_PREFIX}{branch}"


def commits_ahead(common: Path, tip: str, base_refs: list[str]) -> list[str] | None:
    # The commits of `tip` on none of `base_refs`, newest first, one "<short hash> <subject>"
    # line each.
    output = _output(
        [*_read_repository(common), "log", "--format=%h %s", tip, "--not", *base_refs, "--"]
    )
    return [line for line in output.splitlines() if line] if output is not None else None


def is_ancestor(common: Path, tip: str, ref: str) -> bool:
    completed = _run([*_read_repository(common), "merge-base", "--is-ancestor", tip, ref])
    return completed is not None and completed.returncode == 0


def merge_base(common: Path, tip: str, base: str) -> str | None:
    # The best common ancestor; "" when the histories share none, None when git cannot tell.
    completed = _run([*_read_repository(common), "merge-base", tip, base])
    if completed is None:
        return None
    if completed.returncode == 1 and not completed.stdout.strip():
        return ""
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def commits_between(common: Path, start: str, end: str, limit: int) -> list[str] | None:
    # The non-merge commits on `end` since `start`, newest first, at most `limit` + 1 (so a
    # caller can tell the limit was passed).
    output = _output(
        [
            *_read_repository(common),
            "rev-list",
            "--no-merges",
            f"--max-count={limit + 1}",
            f"{start}..{end}",
            "--",
        ]
    )
    return [line for line in output.split() if line] if output is not None else None


def _patch_ids(common: Path, patches: bytes) -> dict[str, str] | None:
    # `git patch-id --stable` over diff output: the patch-id of each commit in it, by commit
    # (a diff between two commits comes out under the all-zero commit).
    output = _run_bytes([*_read_repository(common), "patch-id", "--stable"], patches)
    if output is None:
        return None
    ids: dict[str, str] = {}
    for line in output.decode("ascii", errors="replace").splitlines():
        patch_id, _separator, commit = line.partition(" ")
        if patch_id and commit:
            ids[commit] = patch_id
    return ids


def diff_patch_id(common: Path, start: str, end: str) -> str | None:
    # The patch-id of the whole change from `start` to `end` (`git diff-tree`, plumbing, so
    # the user's diff settings do not apply); "" when there is no change,
    # UNIDENTIFIABLE_PATCH_ID when there is one without a patch-id, None when git cannot tell.
    diff = _run_bytes(
        [*_read_repository(common), "diff-tree", "-r", *_PATCH_OPTIONS, start, end, "--"], b""
    )
    if diff is None:
        return None
    if not diff.strip():
        return ""
    ids = _patch_ids(common, diff)
    if ids is None or len(ids) > 1:
        return None
    return next(iter(ids.values())) if ids else UNIDENTIFIABLE_PATCH_ID


def _is_commit_line(line: bytes) -> bool:
    # `git diff-tree --stdin` starts each commit's diff with a line holding only its id.
    text = line.decode("ascii", errors="replace")
    return len(text) in _COMMIT_LINE_LENGTHS and _HEX_DIGITS.issuperset(text)


def commit_patch_ids(common: Path, commits: list[str]) -> dict[str, str] | None:
    # The patch-id of each commit's own change (`git diff-tree -p` against its parent): "" for
    # a commit that changes nothing, UNIDENTIFIABLE_PATCH_ID for one whose change has no
    # patch-id. None when git cannot tell.
    if not commits:
        return {}
    patches = _run_bytes(
        [*_read_repository(common), "diff-tree", "--stdin", "--root", "-r", *_PATCH_OPTIONS],
        "".join(f"{commit}\n" for commit in commits).encode("ascii"),
    )
    if patches is None:
        return None
    shown = {line.decode("ascii") for line in patches.splitlines() if _is_commit_line(line)}
    ids = _patch_ids(common, patches) if patches.strip() else {}
    if ids is None:
        return None
    return {
        commit: ids.get(commit, UNIDENTIFIABLE_PATCH_ID if commit in shown else "")
        for commit in commits
    }


def git_sees_merged(common: Path, branch: str) -> bool:
    # What `git branch -d` checks: the branch is merged into its upstream when it has one,
    # else into HEAD (the main worktree's, as herdrmap runs it). False when git cannot tell.
    output = _output(
        [*_read_repository(common), "for-each-ref", "--format=%(upstream)", branch_ref(branch)]
    )
    upstream = output.strip() if output else ""
    target = upstream if upstream and _ref_tips(common, [upstream]) else "HEAD"
    return is_ancestor(common, branch_ref(branch), target)


def last_fetched(common: Path) -> float | None:
    # When the repository was last fetched: the newest modification time of its FETCH_HEAD
    # and each worktree's own (git keeps one per worktree); None when it has never been (or
    # none can be read). An empty FETCH_HEAD does not count: git truncates it when a fetch
    # starts, so a fetch that failed leaves it empty, while one that fetched anything lists
    # it. Reads the times and sizes only.
    candidates = [common / _FETCH_HEAD, *(common / _WORKTREES_FOLDER).glob(f"*/{_FETCH_HEAD}")]
    times: list[float] = []
    for candidate in candidates:
        try:
            status = candidate.stat()
        except OSError:
            continue
        if status.st_size:
            times.append(status.st_mtime)
    return max(times) if times else None


def configured_ssh_command(common: Path) -> str | None:
    # The repository's core.sshCommand (from any config level); None when it is not set.
    output = _output([*_read_repository(common), "config", "--get", "core.sshCommand"])
    return output.strip() if output and output.strip() else None


def fetch_targets(common: Path) -> list[tuple[str, str]]:
    # (remote, default branch) for each remote `worktree ls` fetches: the remotes of the
    # default branch's related remote-tracking candidates. Empty without a remote, or when the
    # default branch has no remote-tracking candidate.
    remote_names = remotes(common) or []
    if not remote_names:
        return []
    default = default_branch(common, remote_names)
    if default is None:
        return []
    return [(remote, default.name) for remote in default.tracking_remotes]


def fetch_command(common: Path, remote: str, branch: str) -> list[str]:
    # Fetches only the default branch into its remote-tracking ref: no tags, no submodules, no
    # prune, no auto maintenance or commit-graph write, and no opportunistic updates through
    # the configured refspecs (--refmap=), so no local branch, the index or a working tree is
    # ever touched. FETCH_HEAD is never written (the user's stays as it was, even when the
    # fetch fails); herdrmap records its own fetch times instead (fetch_record).
    return [
        _GIT,
        *_repository(common),
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-prune",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        "--no-write-commit-graph",
        "--refmap=",
        remote,
        f"+{branch_ref(branch)}:{_REMOTES_PREFIX}{remote}/{branch}",
    ]


def remove_worktree(common: Path, path: Path, *, force: bool) -> tuple[bool, str]:
    # `git worktree remove`: git itself refuses a worktree with changes unless forced.
    force_flag = ["--force"] if force else []
    completed = _run(
        [*_repository(common), "worktree", "remove", *force_flag, str(path)],
        timeout=_WRITE_TIMEOUT_SECONDS,
    )
    if completed is None:
        return False, "git did not finish"
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail


def delete_merged_branch(common: Path, branch: str) -> tuple[bool, str]:
    # `git branch -d` (never -D): git refuses a branch it does not see as merged.
    completed = _run([*_repository(common), "branch", "-d", branch], timeout=_WRITE_TIMEOUT_SECONDS)
    if completed is None:
        return False, "git did not finish"
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail
