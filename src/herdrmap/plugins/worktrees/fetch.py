from __future__ import annotations

import math
import os
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from herdrmap.plugins.worktrees import git
from herdrmap.plugins.worktrees.fetch_record import FetchRecord, RemoteListing, last_fetched
from herdrmap.plugins.worktrees.models import FetchOutcome, FetchSkip
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# `worktree ls` fetches at most this many repositories at once.
FETCH_WORKERS = 6
# Each repository's fetch (all its remotes) is killed past this many seconds.
FETCH_TIMEOUT_SECONDS = 20.0
# `worktree rm`'s asked remote branch delete is killed past this many seconds: longer than a
# fetch, since the owner's pre-push hooks run (herdrmap never skips them).
DELETE_TIMEOUT_SECONDS = 60.0
# The fetch phase's limit, counted from its start: no fetch starts after it, the ones still
# running are killed, and the reads that decide what to fetch stop between git calls (one
# read already running may add up to its own 10s timeout).
FETCH_DEADLINE_SECONDS = 60.0
# A repository last fetched (FETCH_HEAD, or herdrmap's own record) less than this long ago is
# not fetched again, so repeated runs stay fast.
FETCH_FRESH_SECONDS = 15 * 60.0
# The ssh command a fetch uses when the user set none: never asks, gives up connecting soon.
DEFAULT_SSH_COMMAND = "ssh -o BatchMode=yes -o ConnectTimeout=10"
_BATCH_MODE_OPTION = "-o BatchMode=yes"
_SSH_PROGRAM = "ssh"
# A user ssh command with any of these is shell code herdrmap does not edit.
_SHELL_CHARACTERS = frozenset(";|&$`<>()\n\\'\"")
# A running fetch checks this often whether the phase was stopped.
_POLL_SECONDS = 0.25
# Seconds to reap a killed fetch whose output a leftover process still holds open.
_REAP_SECONDS = 2.0
# git's first fatal line is kept whole up to this length (it often names the remote's URL).
_SHORT_MESSAGE_LENGTH = 300
_AUTHENTICATION = "authentication"
_NETWORK = "network"
# How git's reason starts when the branch asked for is gone from the remote.
_GONE_REMOTE_BRANCH = "couldn't find remote ref"
_REF_LOCKED = "ref locked (another git process is using it)"
_REF_LOCK_SIGNS = ("cannot lock ref",)
# How git push reports a lease that no longer holds: the remote branch is not at the commit
# herdrmap named.
_MOVED_ON_REMOTE = "it moved on the remote since it was checked"
_STALE_LEASE_SIGNS = ("(stale info)",)
# Phrases a remote (or its transport) gives when it refused the credentials; a local
# "Permission denied" (a file herdrmap cannot write) is not one of them.
_AUTHENTICATION_SIGNS = (
    "permission denied (publickey",
    "permission denied (keyboard-interactive",
    "permission denied (password",
    "remote: permission",
    "remote: invalid username or password",
    "authentication failed",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "host key verification failed",
    "returned error: 401",
    "returned error: 403",
)
_NETWORK_SIGNS = (
    "could not resolve host",
    "could not resolve hostname",
    "temporary failure in name resolution",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "connection reset",
    "network is unreachable",
    "no route to host",
    "failed to connect",
)


def ssh_command_for_fetch(user_command: str | None) -> str:
    # The user's own ssh command with -o BatchMode=yes added when that is safe: a plain ssh
    # invocation (its program is ssh, no shell code, no BatchMode of its own). Anything else
    # (plink, a wrapper script, shell code) is used as it is. Without one, DEFAULT_SSH_COMMAND.
    if user_command is None or not user_command.strip():
        return DEFAULT_SSH_COMMAND
    if "batchmode" in user_command.lower() or _SHELL_CHARACTERS.intersection(user_command):
        return user_command
    words = shlex.split(user_command)
    if not words or Path(words[0]).name != _SSH_PROGRAM or words[-1] == "--":
        return user_command
    return f"{user_command} {_BATCH_MODE_OPTION}"


def fetch_environment(
    base: Mapping[str, str], configured_ssh_command: str | None = None
) -> dict[str, str]:
    # `base` with every prompt turned off: no terminal prompt, no askpass program (git's or
    # ssh's), no Git Credential Manager dialog, and ssh in batch mode. GIT_SSH_COMMAND (else
    # the repository's core.sshCommand, which it would override) keeps the user's command;
    # with only GIT_SSH set, that is left alone.
    environment = dict(base)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment["GIT_ASKPASS"] = ""
    environment["GCM_INTERACTIVE"] = "never"
    environment.pop("SSH_ASKPASS", None)
    user_command = base.get("GIT_SSH_COMMAND") or configured_ssh_command
    if user_command or not base.get("GIT_SSH"):
        environment["GIT_SSH_COMMAND"] = ssh_command_for_fetch(user_command)
    return environment


def describe_fetch_error(stderr: str) -> str:
    # The short reason a fetch, ls-remote or push failed: "ref locked (...)", "it moved on the
    # remote ...", "authentication", "network", else git's first fatal (or error) line, cut
    # short.
    lowered = stderr.lower()
    if any(sign in lowered for sign in _REF_LOCK_SIGNS):
        return _REF_LOCKED
    if any(sign in lowered for sign in _STALE_LEASE_SIGNS):
        return _MOVED_ON_REMOTE
    if any(sign in lowered for sign in _AUTHENTICATION_SIGNS):
        return _AUTHENTICATION
    if any(sign in lowered for sign in _NETWORK_SIGNS):
        return _NETWORK
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    first = next(
        (line for line in lines if line.startswith(("fatal:", "error:"))),
        lines[0] if lines else "git exited with an error",
    )
    message = first.removeprefix("fatal:").removeprefix("error:").strip()
    if len(message) > _SHORT_MESSAGE_LENGTH:
        return f"{message[: _SHORT_MESSAGE_LENGTH - 3]}..."
    return message


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    # Stops a fetch that ran out of time with everything it started (each fetch leads its own
    # process group). Only for a process not yet reaped, so its pid (the group id) cannot have
    # been reused; a group already gone is fine.
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        return


def _reap(process: subprocess.Popen[bytes]) -> None:
    try:
        process.communicate(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class _FetchRun:
    # The fetch phase: its deadline, and whether it was stopped. Each fetch is started, waited
    # on, killed and reaped by its own worker thread only, never signalled from another.
    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self._lock = threading.Lock()
        self._stopped = False

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def past_deadline(self) -> bool:
        return self.stopped or time.monotonic() >= self.deadline

    def stop(self) -> None:
        with self._lock:
            self._stopped = True


def _stopped_message() -> str:
    return f"stopped at the {FETCH_DEADLINE_SECONDS:g}s limit for fetching"


def _not_started_message() -> str:
    return f"not started within the {FETCH_DEADLINE_SECONDS:g}s limit for fetching"


def _wait_for(
    process: subprocess.Popen[bytes], deadline: float, run: _FetchRun
) -> tuple[bytes, bytes, bool]:
    # (stdout, stderr, finished): waits in short steps until the process ends, `deadline`
    # passes or the phase is stopped. On a clean exit nothing is signalled, so helpers git
    # left running on purpose stay alive.
    while True:
        try:
            output, errors = process.communicate(
                timeout=max(0.0, min(_POLL_SECONDS, deadline - time.monotonic()))
            )
        except subprocess.TimeoutExpired:
            if run.stopped or time.monotonic() >= deadline:
                return b"", b"", False
            continue
        return output, errors, True


def _run_fetch(
    command: list[str],
    environment: dict[str, str],
    deadline: float,
    run: _FetchRun,
    limit_seconds: float | None = None,
) -> str | None:
    # One git fetch (or push); None when it succeeded, else why it did not.
    _output, error = _run_remote(command, environment, deadline, run, limit_seconds)
    return error


def _run_remote(
    command: list[str],
    environment: dict[str, str],
    deadline: float,
    run: _FetchRun,
    limit_seconds: float | None = None,
) -> tuple[bytes, str | None]:
    # One git command that talks to a remote, never interactive: (its stdout, None) when it
    # succeeded, else (b"", why it did not). A timeout reports `limit_seconds` when given,
    # else the time this command had.
    if run.past_deadline():
        return b"", _not_started_message()
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=True,
        )
    except OSError as e:
        return b"", f"could not run git: {e}"
    try:
        output, errors, finished = _wait_for(process, deadline, run)
    except BaseException:
        _kill_group(process)
        _reap(process)
        raise
    if not finished:
        _kill_group(process)
        _reap(process)
        if run.past_deadline():
            return b"", _stopped_message()
        allowed = limit_seconds if limit_seconds is not None else deadline - started
        return b"", f"timed out after {round(allowed)}s"
    if process.returncode == 0:
        return output, None
    return b"", describe_fetch_error(errors.decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class _FetchPlan:
    # What to do for one repository: fetch `targets` (when `fetch_due`) and list the
    # remotes in `listing_due`, or report `outcome`. `stored_heads` are the recorded
    # listings still fresh, used for a repository whose fetch is recent.
    common: Path
    targets: git.FetchTargets
    ssh_command: str | None = None
    outcome: FetchOutcome | None = None
    fetch_due: bool = True
    listing_due: list[str] = field(default_factory=list)
    stored_heads: dict[str, dict[str, str]] = field(default_factory=dict)


def _is_recent(common: Path, record: FetchRecord) -> bool:
    fetched = last_fetched(common, record)
    return (
        fetched is not None
        and (datetime.now(tz=UTC) - fetched).total_seconds() < FETCH_FRESH_SECONDS
    )


def _fresh_listings(
    common: Path, record: FetchRecord, remotes: list[str]
) -> dict[str, dict[str, str]]:
    # The recorded listings of `remotes` made in the last FETCH_FRESH_SECONDS.
    now = time.time()
    return {
        remote: listing.heads
        for remote, listing in record.listings(common).items()
        if remote in remotes and now - listing.listed_at < FETCH_FRESH_SECONDS
    }


def _plan(
    common: Path, run: _FetchRun, record: FetchRecord, configured_trunk: str | None
) -> _FetchPlan | None:
    # None when there is nothing to fetch (no remote, no remote-tracking default branch) or
    # the phase ran out of time before that was known; a recent fetch is skipped. Checks the
    # deadline between its git reads.
    if run.past_deadline():
        return None
    targets = git.fetch_targets(common, configured_trunk)
    if not targets.default:
        return None
    worktree_branches = [entry.branch for entry in git.list_worktrees(common) if entry.branch]
    needed = targets.listed_remotes(worktree_branches)
    fetch_due = not _is_recent(common, record)
    stored = {} if fetch_due else _fresh_listings(common, record, needed)
    listing_due = [remote for remote in needed if remote not in stored]
    if not fetch_due and not listing_due:
        # Fresh only when both the fetch and every listing it needs are.
        return _FetchPlan(
            common,
            targets,
            outcome=FetchOutcome(fetched=None, skipped=FetchSkip.RECENT, remote_heads=stored),
        )
    if run.past_deadline():
        return _FetchPlan(common, targets, outcome=_not_started())
    ssh_command = git.configured_ssh_command(common)
    if run.past_deadline():
        return _FetchPlan(common, targets, outcome=_not_started())
    return _FetchPlan(
        common,
        targets,
        ssh_command=ssh_command,
        fetch_due=fetch_due,
        listing_due=listing_due,
        stored_heads=stored,
    )


def _not_started() -> FetchOutcome:
    return FetchOutcome(fetched=False, error=_not_started_message())


def _not_reached(plan: _FetchPlan) -> FetchOutcome:
    # A planned repository the phase never reached: a fetch not started, or, for a recent
    # fetch that only needed listing, its listing not started (the fetch stays skipped).
    if plan.fetch_due:
        return _not_started()
    return FetchOutcome(
        fetched=None,
        skipped=FetchSkip.RECENT,
        remote_heads=plan.stored_heads,
        listing_error=f"could not list branches: {_not_started_message()}",
    )


def _fetch_repository(plan: _FetchPlan, run: _FetchRun, record: FetchRecord) -> FetchOutcome:
    if run.past_deadline():
        return _not_reached(plan)
    environment = fetch_environment(os.environ, plan.ssh_command)
    repository_deadline = min(time.monotonic() + FETCH_TIMEOUT_SECONDS, run.deadline)
    if plan.fetch_due:
        for remote, branch in plan.targets.default:
            error = _run_fetch(
                git.fetch_command(plan.common, remote, branch),
                environment,
                repository_deadline,
                run,
            )
            if error is not None:
                logger.info(f"fetch of {remote}/{branch} into {plan.common} failed: {error}")
                return FetchOutcome(fetched=False, error=error)
        record.record(plan.common, time.time())
        failure = _fetch_unless_gone(
            plan.common, plan.targets.trunk, environment, repository_deadline, run
        )
        if failure is not None:
            return FetchOutcome(fetched=False, error=failure.reason)
    listed, listing_failure = _list_heads(
        plan.common, plan.listing_due, environment, repository_deadline, run, record
    )
    return FetchOutcome(
        fetched=True if plan.fetch_due else None,
        skipped=None if plan.fetch_due else FetchSkip.RECENT,
        remote_heads={**plan.stored_heads, **listed},
        listing_error=listing_error_text(listing_failure),
    )


def listing_error_text(failure: RefreshFailure | None) -> str | None:
    # How a failed ls-remote is reported: "could not list branches on origin: network".
    if failure is None:
        return None
    return f"could not list branches on {failure.remote}: {failure.reason}"


def _fetch_unless_gone(
    common: Path,
    targets: list[tuple[str, str]],
    environment: dict[str, str],
    deadline: float,
    run: _FetchRun,
    limit_seconds: float | None = None,
) -> RefreshFailure | None:
    # Fetches each (remote, branch) on its own after the default branch: the trunk, or a
    # worktree branch's upstream. A branch gone from the remote is not a failure (it is
    # logged); the first other failure stops it.
    for remote, branch in targets:
        error = _run_fetch(
            git.fetch_command(common, remote, branch), environment, deadline, run, limit_seconds
        )
        if error is None:
            continue
        if error.startswith(_GONE_REMOTE_BRANCH):
            logger.info(f"{remote}/{branch} of {common} is gone from the remote")
            continue
        logger.info(f"fetch of {remote}/{branch} into {common} failed: {error}")
        return RefreshFailure(remote=remote, reason=error)
    return None


def _list_heads(
    common: Path,
    remotes: list[str],
    environment: dict[str, str],
    deadline: float,
    run: _FetchRun,
    record: FetchRecord,
    limit_seconds: float | None = None,
) -> tuple[dict[str, dict[str, str]], RefreshFailure | None]:
    # One read-only `git ls-remote --heads` per remote: ({remote: {branch: commit}} for the
    # remotes it could list, the first failure). Each successful listing is kept in `record`
    # (so a run that skips the repository as recent judges by it); a remote that could not be
    # listed is left out, so its upstreams fall back to git's own [gone] marker.
    heads: dict[str, dict[str, str]] = {}
    first_failure: RefreshFailure | None = None
    for remote in remotes:
        output, error = _run_remote(
            git.ls_remote_command(common, remote), environment, deadline, run, limit_seconds
        )
        if error is not None:
            logger.info(f"ls-remote of {remote} for {common} failed: {error}")
            first_failure = first_failure or RefreshFailure(remote=remote, reason=error)
            continue
        heads[remote] = git.remote_heads_from(output.decode("utf-8", errors="replace"))
        record.record_listing(common, remote, RemoteListing(time.time(), heads[remote]))
    return heads, first_failure


def _in_pool[Item, Result](
    work: Callable[[Item], Result], items: list[Item], run: _FetchRun
) -> list[Result | None]:
    # Each item's result in order, FETCH_WORKERS at a time; None for one never started
    # before the phase's deadline. Every job has ended when this returns.
    if not items:
        return []
    executor = ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(items)))
    futures = [executor.submit(work, item) for item in items]
    try:
        wait(futures, timeout=max(0.0, run.deadline - time.monotonic()))
    finally:
        run.stop()
        executor.shutdown(wait=True, cancel_futures=True)
    return [None if future.cancelled() else future.result() for future in futures]


def fetch_repositories(
    common_dirs: list[Path],
    record: FetchRecord | None = None,
    announce: Callable[[int], None] | None = None,
    trunks_by_common: Mapping[Path, str] | None = None,
) -> dict[Path, FetchOutcome]:
    """Fetch each repository's default branch from the remotes `worktree ls` compares with,
    and its trunk (configured in `trunks_by_common`, by common dir, else worked out) in the
    same fetch when that differs, FETCH_WORKERS at a time, each within FETCH_TIMEOUT_SECONDS
    and all within FETCH_DEADLINE_SECONDS; never asks for credentials and never writes FETCH_HEAD.
    After a successful fetch, one read-only `git ls-remote --heads` per remote the run needs
    (the default branch's, the trunk's, and those its worktrees' branches track; within the
    same limits) gives the outcome's `remote_heads`, so a deleted upstream is seen without
    pruning; a failed listing is reported apart (`listing_error`) and does not fail the
    fetch. A repository with nothing to fetch is left out; one fetched in the last
    FETCH_FRESH_SECONDS whose needed listings are that fresh too (kept in `record`) is
    skipped as recent, with the recorded listings; one fetched recently but not listed is only
    listed. `announce` is told how many will be fetched (not when none).
    Successful fetches are kept in `record`, which is saved. No fetch process is left
    running when this returns, on any path."""
    fetch_record = record if record is not None else FetchRecord()
    configured = trunks_by_common or {}
    planning = _FetchRun(time.monotonic() + FETCH_DEADLINE_SECONDS)
    plans = [
        plan
        for plan in _in_pool(
            lambda common: _plan(common, planning, fetch_record, configured.get(common)),
            common_dirs,
            planning,
        )
        if plan is not None
    ]
    outcomes = {plan.common: plan.outcome for plan in plans if plan.outcome is not None}
    due = [plan for plan in plans if plan.outcome is None]
    # Only repositories due a fetch are announced; one only listed again is quick.
    fetch_due = [plan for plan in due if plan.fetch_due]
    if fetch_due and announce is not None:
        announce(len(fetch_due))
    fetching = _FetchRun(planning.deadline)
    results = _in_pool(lambda plan: _fetch_repository(plan, fetching, fetch_record), due, fetching)
    for plan, result in zip(due, results, strict=True):
        outcomes[plan.common] = result if result is not None else _not_reached(plan)
    fetch_record.save()
    return outcomes


@dataclass(frozen=True)
class RefreshFailure:
    # Why `worktree rm` could not refresh its repository: the remote it was fetching from and
    # the short reason.
    remote: str
    reason: str


@dataclass(frozen=True)
class RefreshResult:
    # How `worktree rm`'s refresh went: why its fetch failed (None when it succeeded or there
    # was nothing to fetch), why a remote could not be listed (apart from the fetch), and the
    # branches on each remote it could list ({remote: {branch: commit}}).
    failure: RefreshFailure | None = None
    listing_failure: RefreshFailure | None = None
    remote_heads: dict[str, dict[str, str]] = field(default_factory=dict)


def refresh_repository(
    common: Path,
    branch: str | None,
    record: FetchRecord | None = None,
    announce: Callable[[list[str]], None] | None = None,
    configured_trunk: str | None = None,
) -> RefreshResult:
    """Fetch one repository for `worktree rm`: the default branch from the remotes
    `worktree ls --fetch` uses, then the trunk when it differs, then the worktree branch's own
    upstream (when it has one), each with the same narrow command and non-interactive
    environment, then one read-only `git ls-remote --heads` per remote it needs (the default
    branch's, the trunk's and the branch's upstream remote), all within FETCH_TIMEOUT_SECONDS.
    A recent fetch is not skipped. A trunk or upstream branch gone from the remote is not a
    failure, and a failed listing is reported apart from the fetch. A successful fetch of the
    default branch and each successful listing are kept in `record`, which is saved.
    `announce` is told the remotes before anything is fetched."""
    targets = git.fetch_targets(common, configured_trunk)
    if not targets.default:
        return RefreshResult()
    fetch_record = record if record is not None else FetchRecord()
    upstream = git.branch_upstream(common, branch) if branch is not None else None
    later = [*targets.trunk]
    if upstream is not None and not targets.covers(*upstream):
        later.append(upstream)
    if announce is not None:
        remotes = [remote for remote, _branch in [*targets.default, *later]]
        announce(list(dict.fromkeys(remotes)))
    environment = fetch_environment(os.environ, git.configured_ssh_command(common))
    # No phase deadline: only this repository's own limit applies.
    run = _FetchRun(math.inf)
    repository_deadline = time.monotonic() + FETCH_TIMEOUT_SECONDS
    for remote, remote_branch in targets.default:
        error = _run_fetch(
            git.fetch_command(common, remote, remote_branch),
            environment,
            repository_deadline,
            run,
            FETCH_TIMEOUT_SECONDS,
        )
        if error is not None:
            logger.info(f"refresh of {remote}/{remote_branch} into {common} failed: {error}")
            return RefreshResult(failure=RefreshFailure(remote=remote, reason=error))
    fetch_record.record(common, time.time())
    fetch_record.save()
    failure = _fetch_unless_gone(
        common, later, environment, repository_deadline, run, FETCH_TIMEOUT_SECONDS
    )
    if failure is not None:
        return RefreshResult(failure=failure)
    needed = targets.listed_remotes([branch] if branch is not None else [])
    if upstream is not None:
        needed = list(dict.fromkeys([*needed, upstream[0]]))
    heads, listing_failure = _list_heads(
        common, needed, environment, repository_deadline, run, fetch_record, FETCH_TIMEOUT_SECONDS
    )
    fetch_record.save()
    return RefreshResult(listing_failure=listing_failure, remote_heads=heads)


def delete_remote_branch(
    common: Path, remote: str, branch: str, expected_commit: str
) -> str | None:
    """Delete `branch` on `remote` with `git push --force-with-lease=refs/heads/<branch>:
    <expected_commit> --delete`: the remote refuses when the branch is no longer at that exact
    commit. Never interactive (the fetch environment), within DELETE_TIMEOUT_SECONDS; the
    owner's pre-push hooks run (no --no-verify). The only write herdrmap makes to a remote;
    `worktree rm` calls it only after the person said yes. None when it was deleted, else
    why not."""
    environment = fetch_environment(os.environ, git.configured_ssh_command(common))
    error = _run_fetch(
        git.delete_remote_branch_command(common, remote, branch, expected_commit),
        environment,
        time.monotonic() + DELETE_TIMEOUT_SECONDS,
        _FetchRun(math.inf),
        DELETE_TIMEOUT_SECONDS,
    )
    if error is None:
        logger.info(f"deleted {remote}/{branch} of {common} at {expected_commit}")
    else:
        logger.info(f"could not delete {remote}/{branch} of {common}: {error}")
    return error
