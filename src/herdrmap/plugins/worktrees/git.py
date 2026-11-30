from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from herdrmap.plugins.worktrees.models import DefaultBranch, GitWorktree, Trunk, TrunkSource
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
# How many local branches must track one remote-tracking branch (under another name) for it
# to be worked out as the repository's trunk.
TRUNK_MIN_TRACKING_BRANCHES = 2
# repository_refs separates its fields with NUL, which no ref, remote name or path holds;
# a line has the commit, ref, symbolic target and committer date ("<seconds> <zone>"), then
# the upstream's ref, remote and ref on that remote.
_REF_FIELD_SEPARATOR = "\0"
_REF_FIELDS = 4
_UPSTREAM_FIELDS = 3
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
_GIT_ENTRY = ".git"
_GIT_FILE_PREFIX = "gitdir:"
_COMMON_DIR_FILE = "commondir"
_REFTABLE_FOLDER = "reftable"
# What makes a folder look like a git folder to git's own discovery (a bare repository).
_GIT_FOLDER_MARKERS = ("HEAD", "objects", "refs")
# Environment that changes how git finds a repository from a folder: with any of them set,
# every folder is asked of git itself.
_DISCOVERY_ENVIRONMENT = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)
# The (common dir, setting) pairs a missing configured trunk was already warned about.
_WARNED_TRUNKS: set[tuple[Path, str]] = set()
_WARNED_TRUNKS_LOCK = threading.Lock()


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


class History(Protocol):
    # Answers about commits that are fixed by the commits they name (merge bases and
    # ancestry): LIVE_HISTORY asks git every time; a cache can answer from what it kept.
    def merge_base(self, common: Path, tip: str, base: str) -> str | None: ...

    def is_ancestor(self, common: Path, commit: str, descendant: str) -> bool: ...


class LiveHistory:
    def merge_base(self, common: Path, tip: str, base: str) -> str | None:
        return merge_base(common, tip, base)

    def is_ancestor(self, common: Path, commit: str, descendant: str) -> bool:
        return is_ancestor(common, commit, descendant)


LIVE_HISTORY = LiveHistory()


@dataclass(frozen=True)
class DiskDiscovery:
    # What the files on disk say about the repository holding a folder. `checked` False:
    # they cannot settle it, ask git. Checked with no `common`: no repository holds it.
    # Checked with `common`: the checkout at `top_level` names that common git folder, which
    # the caller still confirms against the repository's own worktree list.
    checked: bool
    top_level: Path | None = None
    common: Path | None = None


_ASK_GIT = DiskDiscovery(checked=False)


def _kind(path: Path) -> str | None:
    # "folder", "file" or "absent" (symlinks followed); None when it cannot be read.
    try:
        path.stat()
    except FileNotFoundError, NotADirectoryError:
        return "absent"
    except OSError:
        return None
    if path.is_dir():
        return "folder"
    return "file" if path.is_file() else None


def _owned_by_this_user(*paths: Path) -> bool:
    # git refuses a repository another user owns (safe.directory); such a folder is asked of
    # git rather than read here.
    user = os.geteuid()
    if user == 0:
        return False
    try:
        return all(path.stat().st_uid == user for path in paths)
    except OSError:
        return False


def _may_be_git_folder(folder: Path) -> bool:
    return any(_kind(folder / marker) != "absent" for marker in _GIT_FOLDER_MARKERS)


def _git_folder_of(entry: Path, kind: str) -> Path | None:
    # The git folder a .git entry stands for: the folder itself, or the one its
    # "gitdir: <path>" line names (relative to the folder holding it).
    if kind == "folder":
        return entry
    try:
        line = entry.read_text(encoding="utf-8").strip()
    except OSError, UnicodeDecodeError:
        return None
    if not line.startswith(_GIT_FILE_PREFIX):
        return None
    target = Path(line.removeprefix(_GIT_FILE_PREFIX).strip())
    return target if target.is_absolute() else entry.parent / target


def _common_of(git_folder: Path) -> Path | None:
    # A worktree's git folder names the shared one in its commondir file; a main or
    # submodule git folder is its own.
    common_file = git_folder / _COMMON_DIR_FILE
    kind = _kind(common_file)
    if kind == "absent":
        return git_folder.resolve()
    if kind != "file":
        return None
    try:
        named = Path(common_file.read_text(encoding="utf-8").strip())
    except OSError, UnicodeDecodeError:
        return None
    return (named if named.is_absolute() else git_folder / named).resolve()


def discover_on_disk(folder: Path) -> DiskDiscovery:
    # Reads the files git's own discovery reads (the nearest .git above the folder, its
    # gitdir line and commondir file) instead of running git. Anything unusual is left to git:
    # a discovery environment variable, a parent folder on another device than the folder,
    # a folder that may itself be a git folder, a .git that is not plainly a repository, or
    # files another user owns. On macOS /Users and / are different devices, so a folder in
    # no repository there walks up to / and falls back to `git rev-parse`.
    if any(name in os.environ for name in _DISCOVERY_ENVIRONMENT):
        return _ASK_GIT
    try:
        start = folder.resolve()
        device = start.stat().st_dev
    except OSError:
        return _ASK_GIT
    for candidate in (start, *start.parents):
        try:
            # Another device on the way up (git stops there): ask `git rev-parse`.
            if candidate.stat().st_dev != device:
                return _ASK_GIT
        except OSError:
            return _ASK_GIT
        entry = candidate / _GIT_ENTRY
        kind = _kind(entry)
        if kind is None:
            return _ASK_GIT
        if kind == "absent":
            if _may_be_git_folder(candidate):
                return _ASK_GIT
            continue
        git_folder = _git_folder_of(entry, kind)
        common = _common_of(git_folder) if git_folder is not None else None
        if (
            git_folder is None
            or common is None
            or _kind(git_folder / "HEAD") != "file"
            or _kind(common / "objects") != "folder"
            or _kind(common / "refs") != "folder"
            or not _owned_by_this_user(candidate, entry, git_folder)
        ):
            return _ASK_GIT
        return DiskDiscovery(checked=True, top_level=candidate, common=common)
    return DiskDiscovery(checked=True)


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


def ignored_paths(path: Path) -> list[str] | None:
    # The ignored paths in the worktree, relative to it, a fully ignored folder once with a
    # trailing "/" ("node_modules/"); git does not look inside such a folder, so a large one
    # costs no more than a plain status. None when git cannot tell.
    output = _output(
        [
            "--no-optional-locks",
            "-C",
            str(path),
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "--no-empty-directory",
            "-z",
        ]
    )
    if output is None:
        return None
    return [entry for entry in output.split("\0") if entry]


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


@dataclass(frozen=True)
class Upstream:
    # What a local branch tracks: the remote-tracking ref ("refs/remotes/origin/release-2"),
    # its remote ("origin") and the branch's ref on that remote ("refs/heads/release-2").
    ref: str
    remote: str
    merge_ref: str


@dataclass(frozen=True)
class RepositoryRefs:
    # One read of every local branch and remote-tracking ref: its commit, the target of each
    # symbolic one ("" for a ref that is not symbolic), each local branch's upstream (only
    # those that have one; its `ref` is missing from `tips` when git marks it gone) and each
    # ref's committer date in seconds since the epoch (when git gave one).
    tips: dict[str, str] = field(default_factory=dict)
    symbolic: dict[str, str] = field(default_factory=dict)
    upstreams: dict[str, Upstream] = field(default_factory=dict)
    committed_at: dict[str, int] = field(default_factory=dict)

    def tips_of(self, refs: list[str]) -> dict[str, str]:
        return {ref: self.tips[ref] for ref in refs if ref in self.tips}

    def branch_tip(self, branch: str) -> str | None:
        return self.tips.get(branch_ref(branch))

    def remote_tracking_tips(self) -> list[str]:
        # The commits of every remote-tracking branch (symbolic ones like origin/HEAD left
        # out), each once, sorted.
        return sorted(
            {
                commit
                for ref, commit in self.tips.items()
                if ref.startswith(_REMOTES_PREFIX) and not self.symbolic.get(ref)
            }
        )


def repository_refs(common: Path) -> RepositoryRefs | None:
    # All of refs/heads and refs/remotes in one for-each-ref, with each local branch's
    # upstream and each ref's committer date; None when git cannot tell. The commit, ref,
    # symbolic target and date are always read; the upstream fields only when all three are
    # there (a remote named by a path with spaces or odd characters never costs a ref).
    output = _output(
        [
            *_read_repository(common),
            "for-each-ref",
            "--format=%(objectname)%00%(refname)%00%(symref)%00%(committerdate:raw)%00%(upstream)"
            "%00%(upstream:remotename)%00%(upstream:remoteref)",
            _LOCAL_BRANCH_PREFIX,
            _REMOTES_PREFIX,
        ]
    )
    if output is None:
        return None
    tips: dict[str, str] = {}
    symbolic: dict[str, str] = {}
    upstreams: dict[str, Upstream] = {}
    committed_at: dict[str, int] = {}
    for line in output.splitlines():
        fields = line.split(_REF_FIELD_SEPARATOR)
        commit, ref, target, date = [*fields, *[""] * _REF_FIELDS][:_REF_FIELDS]
        if not commit or not ref:
            continue
        tips[ref] = commit
        symbolic[ref] = target
        seconds = date.split(" ")[0]
        if seconds.isdigit():
            committed_at[ref] = int(seconds)
        upstream_fields = fields[_REF_FIELDS:]
        if len(upstream_fields) == _UPSTREAM_FIELDS and all(upstream_fields):
            upstream_ref, upstream_remote, merge_ref = upstream_fields
            upstreams[ref] = Upstream(ref=upstream_ref, remote=upstream_remote, merge_ref=merge_ref)
    return RepositoryRefs(
        tips=tips, symbolic=symbolic, upstreams=upstreams, committed_at=committed_at
    )


def _remote_head(common: Path, refs: RepositoryRefs | None) -> str | None:
    # origin/HEAD's target ref. A symbolic ref is only ever a loose file (packed-refs holds
    # none), so when the refs read shows none and there is no such file, git has none either;
    # a dangling one (its target gone, so for-each-ref leaves it out) is asked of git.
    if refs is not None:
        if _REMOTE_HEAD in refs.symbolic:
            return refs.symbolic[_REMOTE_HEAD] or None
        if (
            _kind(common / _REMOTE_HEAD) == "absent"
            and _kind(common / _REFTABLE_FOLDER) == "absent"
        ):
            return None
    output = _output([*_read_repository(common), "symbolic-ref", "-q", _REMOTE_HEAD])
    return output.strip() if output and output.strip() else None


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


def _newest_refs(history: History, common: Path, tips: dict[str, str]) -> list[str]:
    # The refs (in preference order) that no other one contains: when one is an ancestor of
    # another, only the descendant is kept; refs at the same commit count once.
    kept: list[str] = []
    for ref, commit in tips.items():
        if any(tips[other] == commit for other in kept):
            continue
        others = [other for other in tips if tips[other] != commit]
        if any(history.is_ancestor(common, commit, tips[other]) for other in others):
            continue
        kept.append(ref)
    return kept


def _related_refs(
    history: History, common: Path, tips: dict[str, str], name: str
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
        shares_history = ref == anchor or history.merge_base(common, commit, tips[anchor]) != ""
        (related if shares_history else unrelated)[ref] = commit
    return related, unrelated


def _may_hold(refs: RepositoryRefs, name: str, remote_names: list[str]) -> bool:
    # Whether any candidate ref of the default branch `name` exists, before reading the
    # upstream remote's name from the config.
    return branch_ref(name) in refs.tips or any(
        f"{_REMOTES_PREFIX}{remote}/{name}" in refs.tips for remote in [*remote_names, _ORIGIN]
    )


def default_branch(
    common: Path,
    known_remotes: list[str] | None = None,
    *,
    refs: RepositoryRefs | None = None,
    history: History | None = None,
) -> DefaultBranch | None:
    # origin/HEAD's branch, else main, else master. Its candidate refs are the remote-tracking
    # branch of the local branch's upstream remote, origin's, and the local branch, in that
    # order of preference; `refs` keeps those that exist, share history with origin's (or,
    # without it, the local branch) and that no other candidate contains (two when they have
    # diverged). The newest of the others, which hold an unrelated project, are kept in
    # `unrelated_tips`. Never fetches. The refs are read once (or given, already read), and
    # merge bases and ancestry go through `history` (git itself unless a cache is given).
    remote_list = known_remotes if known_remotes is not None else (remotes(common) or [])
    repository_ref_tips = refs if refs is not None else repository_refs(common)
    reader = history if history is not None else LIVE_HISTORY
    remote_head = _remote_head(common, repository_ref_tips)
    names = (
        [remote_head.removeprefix(f"{_REMOTES_PREFIX}{_ORIGIN}/")]
        if remote_head
        else list(_FALLBACK_DEFAULT_BRANCHES)
    )
    for name in names:
        if repository_ref_tips is None or not _may_hold(repository_ref_tips, name, remote_list):
            continue
        candidate_remotes = [
            remote
            for remote in (_upstream_remote(common, name, remote_list), _ORIGIN)
            if remote is not None
        ]
        found = _compared_branch(common, name, candidate_remotes, repository_ref_tips, reader)
        if found is not None:
            return found
    return None


def _compared_branch(
    common: Path, name: str, candidate_remotes: list[str], refs: RepositoryRefs, reader: History
) -> DefaultBranch | None:
    # The branch `name` as a worktree is compared with it: of the remote-tracking branches of
    # `candidate_remotes` and the local branch (in that order of preference), those that exist,
    # share history with origin's (or, without it, the local branch) and that no other one
    # contains; None when none exists.
    candidates = list(
        dict.fromkeys(
            [
                *(f"{_REMOTES_PREFIX}{remote}/{name}" for remote in candidate_remotes),
                branch_ref(name),
            ]
        )
    )
    tips = refs.tips_of(candidates)
    if not tips:
        return None
    ordered, unrelated = _related_refs(reader, common, tips, name)
    kept_refs = _newest_refs(reader, common, ordered)
    unrelated_refs = _newest_refs(reader, common, unrelated) if unrelated else []
    return DefaultBranch(
        name=name,
        refs=kept_refs,
        tips={ref: ordered[ref] for ref in kept_refs},
        compared_to=short_ref(kept_refs[0]),
        unrelated_tips={ref: unrelated[ref] for ref in unrelated_refs},
        tracking_remotes=[
            remote
            for remote in dict.fromkeys(candidate_remotes)
            if f"{_REMOTES_PREFIX}{remote}/{name}" in ordered
        ],
    )


def _names_default(upstream: Upstream, default: DefaultBranch | None) -> bool:
    return default is not None and (
        upstream.ref in default.tips
        or upstream.ref in default.unrelated_tips
        or upstream.merge_ref == branch_ref(default.name)
    )


def tracked_trunk(refs: RepositoryRefs, default: DefaultBranch | None) -> Upstream | None:
    # The remote-tracking branch the most local branches track, counting only upstreams whose
    # branch has another name than the local branch (a branch pushed with -u tracks its own
    # copy, which says nothing about its base) and that exist. It needs
    # TRUNK_MIN_TRACKING_BRANCHES of them. None when there is none, or when it is the default
    # branch (also on a tie with the default branch); other ties go to the first ref by name.
    counts: dict[str, int] = {}
    tracked: dict[str, Upstream] = {}
    for local_ref, upstream in refs.upstreams.items():
        if (
            not local_ref.startswith(_LOCAL_BRANCH_PREFIX)
            or not upstream.ref.startswith(_REMOTES_PREFIX)
            or upstream.ref not in refs.tips
            or upstream.merge_ref == local_ref
        ):
            continue
        counts[upstream.ref] = counts.get(upstream.ref, 0) + 1
        tracked[upstream.ref] = upstream
    if not counts:
        return None
    most = max(counts.values())
    if most < TRUNK_MIN_TRACKING_BRANCHES:
        return None
    tied = sorted(ref for ref, count in counts.items() if count == most)
    if any(_names_default(tracked[ref], default) for ref in tied):
        return None
    return tracked[tied[0]]


def _trunk_candidate_remotes(
    name: str, preferred_remote: str | None, refs: RepositoryRefs, known_remotes: list[str]
) -> list[str]:
    # The named remote first, then the remote the local branch `name` pulls from (read from
    # the refs, no config read), then origin.
    local_upstream = refs.upstreams.get(branch_ref(name))
    pulls_from = (
        local_upstream.remote
        if local_upstream is not None and local_upstream.remote in known_remotes
        else None
    )
    return list(
        dict.fromkeys(
            remote for remote in (preferred_remote, pulls_from, _ORIGIN) if remote is not None
        )
    )


def _configured_branch(
    configured: str, refs: RepositoryRefs, known_remotes: list[str]
) -> tuple[str | None, str]:
    # (remote, branch name) for a configured trunk: "origin/release-2" (or
    # "refs/remotes/origin/release-2") names origin's release-2 when origin is a known remote,
    # even before its remote-tracking branch exists (a fetch makes it; the local release-2
    # stands in until then), unless a local branch is named "origin/release-2" itself.
    # Anything else ("release-2", "refs/heads/release-2") is a branch name.
    value = configured.strip()
    if value.startswith(_LOCAL_BRANCH_PREFIX):
        return None, value.removeprefix(_LOCAL_BRANCH_PREFIX)
    value = value.removeprefix(_REMOTES_PREFIX)
    remote = next(
        (
            known
            for known in sorted(known_remotes, key=len, reverse=True)
            if value.startswith(f"{known}/")
        ),
        None,
    )
    if remote is None:
        return None, value
    if f"{_REMOTES_PREFIX}{value}" not in refs.tips and branch_ref(value) in refs.tips:
        return None, value
    return remote, value.removeprefix(f"{remote}/")


def _warn_missing_trunk(common: Path, place: Path, configured: str) -> None:
    # Once per repository and setting in a process, however often it is read.
    key = (common, configured)
    with _WARNED_TRUNKS_LOCK:
        if key in _WARNED_TRUNKS:
            return
        _WARNED_TRUNKS.add(key)
    logger.warning(
        f"worktree_trunks: {configured} is not a branch in {place}; using the worked-out trunk"
    )


def trunk(
    common: Path,
    default: DefaultBranch | None,
    refs: RepositoryRefs | None,
    known_remotes: list[str],
    configured: str | None = None,
    *,
    history: History | None = None,
    place: Path | None = None,
) -> Trunk | None:
    # The branch the repository's work is based on: the configured one (worktree_trunks),
    # else the one most branches track (tracked_trunk), else the default branch. Compared like
    # the default branch (_compared_branch); when it is the default branch, `branch` is
    # `default` itself. A configured branch that does not exist is warned about once (when
    # `place`, the main worktree, is given) and the worked-out trunk is used. None without a
    # default branch or a trunk. Reads no more than the refs already read.
    reader = history if history is not None else LIVE_HISTORY
    if refs is None and configured:
        logger.debug(f"worktree_trunks: {configured} skipped for {common}: its refs are unknown")
    if refs is not None and configured:
        remote, name = _configured_branch(configured, refs, known_remotes)
        shown_as = f"{remote}/{name}" if remote is not None else name
        if default is not None and name == default.name:
            return Trunk(branch=default, source=TrunkSource.SETTING, shown_as=shown_as)
        found = _compared_branch(
            common, name, _trunk_candidate_remotes(name, remote, refs, known_remotes), refs, reader
        )
        if found is not None:
            return Trunk(branch=found, source=TrunkSource.SETTING, shown_as=shown_as)
        if place is not None:
            _warn_missing_trunk(common, place, configured)
    upstream = tracked_trunk(refs, default) if refs is not None else None
    if refs is not None and upstream is not None:
        name = upstream.merge_ref.removeprefix(_LOCAL_BRANCH_PREFIX)
        found = _compared_branch(
            common,
            name,
            _trunk_candidate_remotes(name, upstream.remote, refs, known_remotes),
            refs,
            reader,
        )
        if found is not None:
            return Trunk(branch=found, source=TrunkSource.TRACKED, shown_as=short_ref(upstream.ref))
    if default is None:
        return None
    return Trunk(
        branch=default, source=TrunkSource.DEFAULT, shown_as=default.compared_to or default.name
    )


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


def commits_outside(common: Path, tip: str, excluded: list[str]) -> list[str] | None:
    # The commits reachable from `tip` and from none of the `excluded` commits, newest first,
    # one "<short hash> <subject>" line each. The commits go to git on stdin, never on the
    # command line, since they can be many (every remote-tracking branch's).
    revisions = [tip, *(f"^{commit}" for commit in excluded)]
    output = _run_bytes(
        [*_read_repository(common), "log", "--format=%h %s", "--stdin"],
        "".join(f"{revision}\n" for revision in revisions).encode("ascii"),
        timeout=_READ_TIMEOUT_SECONDS,
    )
    if output is None:
        return None
    return [line for line in output.decode("utf-8", errors="replace").splitlines() if line]


def ancestry(common: Path, tip: str, ref: str) -> bool | None:
    # Whether `tip` is `ref` or one of its ancestors; None when git cannot tell (it exits
    # with neither 0 nor 1).
    completed = _run([*_read_repository(common), "merge-base", "--is-ancestor", tip, ref])
    if completed is None or completed.returncode not in {0, 1}:
        return None
    return completed.returncode == 0


def is_ancestor(common: Path, tip: str, ref: str) -> bool:
    # False also when git cannot tell.
    return ancestry(common, tip, ref) is True


def ahead_counts(
    common: Path, branches: list[str], base: str
) -> dict[str, tuple[str, int, int]] | None:
    # For each of the local `branches` that exists: (its commit, how many of its commits are
    # not on `base`, how many of `base`'s are not on it), all in one for-each-ref
    # (%(ahead-behind:), git 2.41 or later). None when git cannot tell; the caller then counts
    # each branch on its own.
    if not branches:
        return {}
    output = _output(
        [
            *_read_repository(common),
            "for-each-ref",
            f"--format=%(objectname) %(refname) %(ahead-behind:{base})",
            *(branch_ref(branch) for branch in branches),
        ]
    )
    if output is None:
        return None
    counts: dict[str, tuple[str, int, int]] = {}
    wanted = {branch_ref(branch): branch for branch in branches}
    for line in output.splitlines():
        parts = line.split(" ")
        if (
            len(parts) != 4
            or parts[1] not in wanted
            or not parts[2].isdigit()
            or not parts[3].isdigit()
        ):
            continue
        counts[wanted[parts[1]]] = (parts[0], int(parts[2]), int(parts[3]))
    return counts


def commits_behind(common: Path, tip: str, base_refs: list[str]) -> int | None:
    # How many commits of `base_refs` are not on `tip`; None when git cannot tell.
    output = _output(
        [*_read_repository(common), "rev-list", "--count", *base_refs, "--not", tip, "--"]
    )
    return int(output.strip()) if output is not None and output.strip().isdigit() else None


def unpushed_counts(common: Path, tips: list[str], excluded: list[str]) -> dict[str, int] | None:
    # For each of the commits `tips`: how many commits reachable from it are reachable from
    # none of the `excluded` commits, all from one rev-list (the commits and their parents,
    # walked here). None when git cannot tell.
    if not tips:
        return {}
    revisions = [*tips, *(f"^{commit}" for commit in excluded)]
    output = _run_bytes(
        [*_read_repository(common), "rev-list", "--parents", "--stdin"],
        "".join(f"{revision}\n" for revision in revisions).encode("ascii"),
        timeout=_READ_TIMEOUT_SECONDS,
    )
    if output is None:
        return None
    parents: dict[str, list[str]] = {}
    for line in output.decode("ascii", errors="replace").splitlines():
        commit, *commit_parents = line.split()
        parents[commit] = commit_parents
    counts: dict[str, int] = {}
    for tip in tips:
        seen: set[str] = set()
        pending = [tip] if tip in parents else []
        while pending:
            commit = pending.pop()
            if commit in seen:
                continue
            seen.add(commit)
            pending.extend(parent for parent in parents[commit] if parent in parents)
        counts[tip] = len(seen)
    return counts


def commit_times(common: Path, commits: list[str]) -> dict[str, int] | None:
    # Each commit's committer date in seconds since the epoch, in one read; None when git
    # cannot tell.
    if not commits:
        return {}
    output = _output(
        [*_read_repository(common), "log", "--no-walk=unsorted", "--format=%H %ct", *commits, "--"]
    )
    if output is None:
        return None
    times: dict[str, int] = {}
    for line in output.splitlines():
        commit, _separator, seconds = line.partition(" ")
        if seconds.isdigit():
            times[commit] = int(seconds)
    return times


def on_a_local_branch(common: Path, commit: str) -> bool | None:
    # Whether some local branch holds the commit; None when git cannot tell.
    output = _output(
        [
            *_read_repository(common),
            "for-each-ref",
            "--count=1",
            f"--contains={commit}",
            "--format=%(refname)",
            _LOCAL_BRANCH_PREFIX,
        ]
    )
    return bool(output.strip()) if output is not None else None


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


@dataclass(frozen=True)
class FetchTargets:
    # (remote, branch) pairs `worktree ls --fetch` and `worktree rm` fetch: the default
    # branch's first, then the trunk's, each in its own fetch, when the trunk is not the
    # default branch. Both empty when there is nothing to fetch.
    default: list[tuple[str, str]] = field(default_factory=list)
    trunk: list[tuple[str, str]] = field(default_factory=list)
    # The remote each local branch tracks, by branch name (known remotes only): the remotes
    # of the branches a run cares about are listed with ls-remote too, so an upstream deleted
    # on its remote is seen as gone without pruning.
    upstream_remotes: dict[str, str] = field(default_factory=dict)

    def covers(self, remote: str, branch: str) -> bool:
        return (remote, branch) in self.default or (remote, branch) in self.trunk

    def listed_remotes(self, branches: Collection[str]) -> list[str]:
        # Each remote this run needs once, in order: the default branch's, the trunk's, then
        # those that `branches` (the ones with worktrees, or the one rm removes) track.
        used = [remote for remote, _branch in [*self.default, *self.trunk]]
        tracked = [
            self.upstream_remotes[branch] for branch in branches if branch in self.upstream_remotes
        ]
        return list(dict.fromkeys([*used, *sorted(tracked)]))


def fetch_targets(common: Path, configured_trunk: str | None = None) -> FetchTargets:
    # The default branch from the remotes of its related remote-tracking candidates, and the
    # trunk (`configured_trunk`, else the one most branches track) from its own when it is
    # not the default branch; a configured "<remote>/<branch>" naming a known remote is
    # fetched from it even before its remote-tracking branch exists. Nothing without a remote,
    # or when the default branch has no remote-tracking candidate.
    remote_names = remotes(common) or []
    if not remote_names:
        return FetchTargets()
    refs = repository_refs(common)
    default = default_branch(common, remote_names, refs=refs)
    if default is None or not default.tracking_remotes:
        return FetchTargets()
    default_targets = [(remote, default.name) for remote in default.tracking_remotes]
    trunk_targets: list[tuple[str, str]] = []
    found = trunk(common, default, refs, remote_names, configured_trunk)
    if found is not None and found.branch is not default:
        trunk_targets.extend(
            (remote, found.branch.name) for remote in found.branch.tracking_remotes
        )
    if configured_trunk and refs is not None:
        configured_remote, configured_name = _configured_branch(
            configured_trunk, refs, remote_names
        )
        named = (configured_remote, configured_name)
        if (
            configured_remote is not None
            and configured_name != default.name
            and named not in trunk_targets
        ):
            trunk_targets.append((configured_remote, configured_name))
    upstream_remotes = (
        {
            ref.removeprefix(_LOCAL_BRANCH_PREFIX): upstream.remote
            for ref, upstream in refs.upstreams.items()
            if ref.startswith(_LOCAL_BRANCH_PREFIX) and upstream.remote in remote_names
        }
        if refs is not None
        else {}
    )
    return FetchTargets(
        default=default_targets, trunk=trunk_targets, upstream_remotes=upstream_remotes
    )


def branch_upstream(common: Path, branch: str) -> tuple[str, str] | None:
    # (remote, branch on that remote) the local branch pulls from, when it is one of the
    # repository's remotes and a branch there; None otherwise (no upstream, a local one).
    known_remotes = remotes(common) or []
    remote = _upstream_remote(common, branch, known_remotes)
    if remote is None:
        return None
    output = _output([*_read_repository(common), "config", "--get", f"branch.{branch}.merge"])
    merge_ref = output.strip() if output else ""
    if not merge_ref.startswith(_LOCAL_BRANCH_PREFIX):
        return None
    return remote, merge_ref.removeprefix(_LOCAL_BRANCH_PREFIX)


def fetch_command(common: Path, remote: str, branch: str) -> list[str]:
    # Fetches only `branch` (the default branch, the trunk or a worktree's upstream) from
    # `remote` into its remote-tracking ref: no tags, no submodules, no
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


def ls_remote_command(common: Path, remote: str) -> list[str]:
    # Lists the branches on `remote` (a read: it writes no ref, no FETCH_HEAD, nothing).
    return [_GIT, *_read_repository(common), "ls-remote", "--heads", remote]


def remote_heads_from(output: str) -> dict[str, str]:
    # `git ls-remote --heads` output as {branch: commit}.
    heads: dict[str, str] = {}
    for line in output.splitlines():
        commit, _separator, ref = line.partition("\t")
        if commit and ref.startswith(_LOCAL_BRANCH_PREFIX):
            heads[ref.removeprefix(_LOCAL_BRANCH_PREFIX)] = commit
    return heads


def delete_remote_branch_command(
    common: Path, remote: str, branch: str, expected_commit: str
) -> list[str]:
    # Deletes `branch` on `remote` only while it is still at `expected_commit` (a lease on
    # that exact commit, never on whatever the remote-tracking ref says); no submodules.
    return [
        _GIT,
        *_repository(common),
        "push",
        "--no-recurse-submodules",
        f"--force-with-lease={branch_ref(branch)}:{expected_commit}",
        "--delete",
        remote,
        branch_ref(branch),
    ]


def local_branch_commit(common: Path, branch: str) -> str | None:
    # The commit the local branch points at now; None when it is gone or git cannot tell.
    output = _output(
        [*_read_repository(common), "rev-parse", "--verify", "--quiet", branch_ref(branch)]
    )
    return output.strip() if output and output.strip() else None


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


def delete_branch_at(common: Path, branch: str, commit: str) -> tuple[bool, str]:
    # `git update-ref -d refs/heads/<branch> <commit>`: git deletes the branch only while it
    # still points at `commit`, so a branch that moved since herdrmap checked it stays.
    completed = _run(
        [*_repository(common), "update-ref", "-d", branch_ref(branch), commit],
        timeout=_WRITE_TIMEOUT_SECONDS,
    )
    if completed is None:
        return False, "git did not finish"
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail
