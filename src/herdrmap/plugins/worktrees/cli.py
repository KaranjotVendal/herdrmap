from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import typer

from herdrmap.core.errors import HostError
from herdrmap.core.exit_codes import ExitCode
from herdrmap.core.models import Terminal
from herdrmap.core.seams import CommandContext
from herdrmap.plugins.worktrees.commit_facts import CommitFactCache
from herdrmap.plugins.worktrees.fetch import (
    DELETE_TIMEOUT_SECONDS,
    FETCH_DEADLINE_SECONDS,
    FETCH_TIMEOUT_SECONDS,
    listing_error_text,
)
from herdrmap.plugins.worktrees.fetch_record import FetchRecord
from herdrmap.plugins.worktrees.inventory import VerdictSettings, inventory
from herdrmap.plugins.worktrees.models import (
    BranchVerdict,
    FolderReason,
    FolderVerdict,
    Owner,
    RemovalPlan,
    RemovalRefusal,
    Worktree,
    WorktreeListing,
)
from herdrmap.plugins.worktrees.removal import (
    delete_stale_branch,
    execute_removal,
    needs_ignored_agreement,
    plan_removal,
    refresh_before_removal,
)
from herdrmap.plugins.worktrees.render import (
    precious_file_lines,
    removal_summary,
    repository_hints,
    worktree_table,
)
from herdrmap.plugins.worktrees.sizes import SizeCache
from herdrmap.plugins.worktrees.squash import PatchIdCache
from herdrmap.plugins.worktrees.verdicts import is_listed
from herdrmap.utils.text import terminal_safe


class FolderChoice(StrEnum):
    # The values of `worktree ls --folder`: the folder verdicts, spelled for a command line.
    SAFE = "safe"
    ASK = "ask"
    KEEP = "keep"
    IN_USE = "in-use"


_FOLDER_VERDICTS = {
    FolderChoice.SAFE: FolderVerdict.SAFE,
    FolderChoice.ASK: FolderVerdict.ASK,
    FolderChoice.KEEP: FolderVerdict.KEEP,
    FolderChoice.IN_USE: FolderVerdict.IN_USE,
}


def stderr_is_terminal() -> bool:
    return sys.stderr.isatty()


def _announce_fetch(count: int) -> None:
    # One progress line on stderr, only for a person watching: never on stdout (--json).
    if not stderr_is_terminal():
        return
    repositories = "repository" if count == 1 else "repositories"
    typer.echo(f"Fetching {count} {repositories} (up to {FETCH_DEADLINE_SECONDS:g}s)...", err=True)


# Refusals no fresh remote data can lift: `worktree rm` decides these before fetching.
_ALWAYS_REFUSED = frozenset(
    {RemovalRefusal.MAIN_WORKTREE, RemovalRefusal.LIVE_SESSION, RemovalRefusal.MISSING}
)


def _announce_refresh(repo: str) -> Callable[[list[str]], None]:
    # One progress line on stderr before `worktree rm` fetches, only for a person watching.
    def announce(remotes: list[str]) -> None:
        if stderr_is_terminal():
            typer.echo(
                terminal_safe(
                    f"Refreshing {repo} from {' and '.join(remotes)} "
                    f"(up to {FETCH_TIMEOUT_SECONDS:g}s)..."
                ),
                err=True,
            )

    return announce


def _refresh(
    worktree: Worktree, record: FetchRecord, trunks: Mapping[Path, str] | None
) -> dict[str, dict[str, str]]:
    # What ls-remote listed ({remote: {branch: commit}}). A failed refresh is one line on
    # stderr; the removal then goes on from local data (and what was listed).
    result = refresh_before_removal(worktree, record, _announce_refresh(worktree.repo), trunks)
    failure = result.failure
    if failure is not None:
        typer.echo(
            terminal_safe(
                f"could not refresh {worktree.repo} from {failure.remote}: {failure.reason}; "
                "deciding on local data"
            ),
            err=True,
        )
    listing_error = listing_error_text(result.listing_failure)
    if listing_error is not None:
        typer.echo(
            terminal_safe(f"{worktree.repo}: {listing_error}; gone branches may show as present"),
            err=True,
        )
    return result.remote_heads


def _plan_or_fail(plan: RemovalPlan | None, path: Path) -> RemovalPlan:
    if plan is None:
        _fail(f"{path} is not a git worktree herdrmap can find", ExitCode.NOT_FOUND)
    return plan


def _fail(message: str, exit_code: ExitCode) -> NoReturn:
    # The message can quote a path, a branch or git's own output.
    typer.echo(f"herdrmap: {terminal_safe(message)}", err=True)
    raise typer.Exit(exit_code)


def _terminals(context: typer.Context) -> list[Terminal]:
    command_context = context.find_object(CommandContext)
    if command_context is None:
        raise RuntimeError(
            "herdrmap worktree runs under the herdrmap app, which sets CommandContext"
        )
    try:
        return command_context.open_host().list_terminals()
    except HostError as e:
        _fail(str(e), ExitCode.HOST_FAILED)


def _owner_names(plan_owners: list[Owner]) -> str:
    return ", ".join(
        f"{owner.address} ({owner.name})" if owner.name else owner.address for owner in plan_owners
    )


# Why a folder kept by its verdict is refused without --force.
_KEEP_REASONS = {
    FolderReason.UNCOMMITTED: "keep: uncommitted: it has uncommitted files",
    FolderReason.UNPUSHED: "keep: unpushed: it has commits on no remote branch and not on trunk",
    FolderReason.UNKNOWN: "keep: unknown: git could not read what removing it would lose",
}


def _refuse_when_unsafe(plan: RemovalPlan, *, force: bool) -> None:
    # The main worktree and a worktree with a live session inside are always refused, and a
    # folder already gone; a folder kept for uncommitted files, unpushed commits or what git
    # could not read only without --force.
    if plan.refusal is RemovalRefusal.MAIN_WORKTREE:
        _fail(
            f"{plan.worktree.path} is the main worktree of {plan.worktree.repo}; "
            "herdrmap never removes it",
            ExitCode.ALWAYS_REFUSED,
        )
    if plan.refusal is RemovalRefusal.MISSING:
        _fail(
            f"{plan.worktree.path} is already gone from disk; to tidy git's record of it, run "
            f"'git worktree prune' in {plan.worktree.common_dir.parent}",
            ExitCode.ALREADY_GONE,
        )
    if plan.refusal is RemovalRefusal.LIVE_SESSION:
        _fail(
            f"live session {_owner_names(plan.live_owners)} is inside {plan.worktree.path}; "
            "stop it first (--force does not override this)",
            ExitCode.ALWAYS_REFUSED,
        )
    if plan.refusal is RemovalRefusal.UNSAFE and not force:
        reason = _KEEP_REASONS.get(
            plan.worktree.folder_reason or FolderReason.UNKNOWN, _KEEP_REASONS[FolderReason.UNKNOWN]
        )
        _fail(f"{reason}; --force removes it anyway", ExitCode.UNSAFE_WITHOUT_FORCE)


def _agree_to_ignored_files(plan: RemovalPlan, *, force: bool, yes: bool) -> None:
    # `git worktree remove` deletes the folder's ignored files with it, so precious ones, and
    # ones git could not read (any of them may be precious), need their own yes: asked unless
    # --yes; --yes alone stops here, --force --yes goes ahead.
    if not needs_ignored_agreement(plan):
        return
    if yes and not force:
        what = (
            "its precious ignored files (listed above)"
            if plan.precious_files
            else "its ignored files, which git could not read,"
        )
        _fail(
            f"{what} would be deleted with it; "
            "--yes does not agree to that: run without --yes to answer, or add --force",
            ExitCode.UNSAFE_WITHOUT_FORCE,
        )
    if yes:
        return
    if plan.precious_files is None:
        question = (
            "Could not read this folder's ignored files; git worktree remove would delete "
            "whatever is there. Delete them too?"
        )
    else:
        typer.echo("git worktree remove deletes these precious ignored files with the folder:")
        for line in precious_file_lines(plan.precious_files):
            typer.echo(terminal_safe(line))
        question = "Delete these too?"
    if not typer.confirm(question, default=False):
        typer.echo("Nothing removed.")
        raise typer.Exit(ExitCode.DECLINED)


def _confirm_or_no(question: str) -> bool:
    # y/N; no answer (stdin ended, not a terminal, or interrupted) is No.
    try:
        return typer.confirm(question, default=False)
    except typer.Abort:
        typer.echo("")
        return False


def _offer_stale_remote_delete(plan: RemovalPlan, *, yes: bool) -> None:
    # After the folder is gone: a stale branch's remote branch is deleted (with the local
    # branch) only when the person says yes to this branch, every time. --yes answers No.
    stale = plan.stale_remote
    branch = plan.worktree.branch
    if stale is None or branch is None:
        return
    kept = f"Branch {branch} and its remote branch {stale.shown_as} kept"
    if yes:
        typer.echo(terminal_safe(f"{kept} (--yes never deletes a remote branch)."))
        return
    question = (
        f"Its remote branch {stale.shown_as} has no commits for {stale.idle_days} days. "
        f"Delete it on {stale.remote} and here?"
    )
    if not _confirm_or_no(terminal_safe(question)):
        typer.echo(terminal_safe(f"{kept}."))
        return
    if stderr_is_terminal():
        typer.echo(
            terminal_safe(f"Deleting {stale.shown_as} (up to {DELETE_TIMEOUT_SECONDS:g}s)..."),
            err=True,
        )
    for message in delete_stale_branch(plan).messages:
        typer.echo(terminal_safe(message))


def create_command_group(
    *,
    roots: Callable[[], list[Path]],
    checkouts: Callable[[], list[Path]],
    size_cache: Callable[[], SizeCache],
    patch_ids: Callable[[], PatchIdCache],
    gh_binary: str,
    fetch_record: Callable[[], FetchRecord] = FetchRecord,
    fetch_by_default: bool = False,
    commit_facts: Callable[[], CommitFactCache] = CommitFactCache,
    trunks: Mapping[Path, str] | None = None,
    verdict_settings: Callable[[], VerdictSettings] | None = None,
) -> typer.Typer:
    """`herdrmap worktree ls` and `herdrmap worktree rm`. `trunks` is the worktree_trunks
    setting (by main worktree path, resolved); `verdict_settings` gives what `ls` judges the
    verdicts by (the time now and the settings; the defaults without it)."""
    group = typer.Typer(no_args_is_help=True, help="List and safely remove git worktrees.")

    @group.command("ls")
    def list_command(
        context: typer.Context,
        orphans: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False,
            "--orphans",
            help="Only worktrees safe to remove (close to --folder safe --state done).",
        ),
        folders: list[FolderChoice] | None = typer.Option(
            None,
            "--folder",
            help="Only worktrees with this folder verdict (repeatable).",
        ),
        states: list[BranchVerdict] | None = typer.Option(
            None,
            "--state",
            help="Only worktrees with this branch state (repeatable).",
        ),
        with_sizes: bool = typer.Option(False, "--size", help="Measure each worktree (cached 1h)."),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        check_prs: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False, "--check-prs", help="Also count merged GitHub pull requests (gh, read only)."
        ),
        as_json: bool = typer.Option(False, "--json", help="Print JSON (schema in README)."),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        fetch: bool | None = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            None,
            "--fetch/--no-fetch",
            help=(
                "Fetch each repository's default branch first, unless fetched in the last 15"
                " minutes (default: off; config worktree_fetch)."
            ),
        ),
    ) -> None:
        """List the worktrees of the repositories your sessions use and of the configured roots."""
        settings = verdict_settings() if verdict_settings is not None else None
        now = settings.now if settings is not None else datetime.now(tz=UTC)
        everything: list[Worktree] = inventory(
            _terminals(context),
            roots(),
            check_prs=check_prs,
            size_cache=size_cache() if with_sizes else None,
            gh_binary=gh_binary,
            checkouts=checkouts(),
            patch_ids=patch_ids(),
            fetch=fetch_by_default if fetch is None else fetch,
            announce_fetch=_announce_fetch,
            fetch_record=fetch_record(),
            commit_facts=commit_facts(),
            trunks=trunks,
            verdict_settings=settings,
        )
        folder_verdicts = {_FOLDER_VERDICTS[choice] for choice in folders or []}
        worktrees = [
            worktree
            for worktree in everything
            if is_listed(
                worktree,
                orphans_only=orphans,
                folders=folder_verdicts,
                states=set(states or []),
            )
        ]
        if as_json:
            typer.echo(WorktreeListing(worktrees=worktrees).model_dump_json(indent=2))
            return
        typer.echo(worktree_table(worktrees, now=now, with_sizes=with_sizes))
        hints = repository_hints(everything, now)
        if hints:
            typer.echo("")
            typer.echo("\n".join(hints))

    @group.command("rm")
    def remove_command(
        context: typer.Context,
        path: Path = typer.Argument(..., help="The worktree folder to remove."),
        force: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False,
            "--force",
            help=(
                "Remove even with uncommitted files, unpushed commits or what git cannot read;"
                " with --yes, also delete precious or unreadable ignored files."
            ),
        ),
        yes: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False,
            "--yes",
            help=(
                "Do not ask to remove; for scripts. Never agrees to precious files alone, and"
                " answers No to deleting a stale remote branch."
            ),
        ),
        no_fetch: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False,
            "--no-fetch",
            help="Do not refresh the repository from its remote first; decide on local data.",
        ),
    ) -> None:
        """Remove one worktree after showing what would be lost and asking y/N."""
        terminals = _terminals(context)

        def plan(
            *, read_ignored: bool, remote_heads: Mapping[str, Mapping[str, str]] | None = None
        ) -> RemovalPlan:
            # Read live every time, with the time now taken afresh.
            settings = verdict_settings() if verdict_settings is not None else None
            return _plan_or_fail(
                plan_removal(
                    path,
                    terminals,
                    roots(),
                    checkouts(),
                    trunks,
                    settings,
                    read_ignored=read_ignored,
                    remote_heads=remote_heads,
                ),
                path,
            )

        # The first plan only decides whether to refresh: the ignored files are listed and
        # measured once, for the plan rm acts on (the first one only with --no-fetch).
        removal = plan(read_ignored=no_fetch)
        # Fetch only when the removal could go ahead, then decide again on the refreshed refs.
        if not no_fetch and removal.refusal not in _ALWAYS_REFUSED:
            remote_heads = _refresh(removal.worktree, fetch_record(), trunks)
            removal = plan(read_ignored=True, remote_heads=remote_heads)
        typer.echo(removal_summary(removal, yes=yes))
        _refuse_when_unsafe(removal, force=force)
        if not yes and not typer.confirm("Remove this worktree?", default=False):
            typer.echo("Nothing removed.")
            raise typer.Exit(ExitCode.DECLINED)
        _agree_to_ignored_files(removal, force=force, yes=yes)
        outcome = execute_removal(
            removal, force=force, delete_precious=needs_ignored_agreement(removal)
        )
        if not outcome.removed:
            _fail(f"git could not remove the worktree: {outcome.message}", ExitCode.GIT_FAILED)
        typer.echo(terminal_safe(outcome.message))
        if outcome.branch_message is not None:
            typer.echo(terminal_safe(outcome.branch_message))
        _offer_stale_remote_delete(removal, yes=yes)

    return group
