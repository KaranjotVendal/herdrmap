from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn

import typer

from herdrmap.backend.links import (
    is_valid_name,
    is_valid_thread,
    link,
    link_thread,
    start,
    unlink,
)
from herdrmap.core.errors import (
    AmbiguousSelectorError,
    HostError,
    HostWriteError,
    InvalidFolderError,
    LinkRefusedError,
    SelectorNotFoundError,
)
from herdrmap.core.exit_codes import ExitCode
from herdrmap.core.models import LinkResult, StartResult
from herdrmap.core.seams import BranchReader, TerminalHost
from herdrmap.utils.text import terminal_safe

_JSON_HELP = "Print JSON."
_THREAD_HELP = "An Inbox thread id (msg_...) to link as well."


def _fail(message: str, exit_code: ExitCode) -> NoReturn:
    # The message can quote session names (an ambiguous selector's candidates).
    typer.echo(f"herdrmap: {terminal_safe(message)}", err=True)
    raise typer.Exit(exit_code)


def _run[Result](action: Callable[[], Result]) -> Result:
    # The backend call, with each error it can raise mapped to its exit code.
    try:
        return action()
    except HostWriteError as e:
        _fail(str(e), ExitCode.HOST_WRITE_FAILED)
    except HostError as e:
        _fail(str(e), ExitCode.HOST_FAILED)
    except SelectorNotFoundError as e:
        _fail(str(e), ExitCode.NOT_FOUND)
    except AmbiguousSelectorError as e:
        _fail(f"{e}: {', '.join(e.candidates)}", ExitCode.AMBIGUOUS)
    except LinkRefusedError as e:
        _fail(str(e), ExitCode.LINK_REFUSED)
    except InvalidFolderError as e:
        raise typer.BadParameter(str(e), param_hint="--cwd") from e


def _checked_thread(thread: str | None) -> str | None:
    if thread is not None and not is_valid_thread(thread):
        raise typer.BadParameter(f"{thread!r} is not an Inbox thread id (msg_...)")
    return thread


def _link_text(result: LinkResult) -> str:
    if result.parent is None:
        return f"{result.address}: Inbox thread {result.inbox_thread}"
    thread = f", Inbox thread {result.inbox_thread}" if result.inbox_thread else ""
    return f"{result.address}: orchestrator {result.parent}{thread}"


def _unlink_text(result: LinkResult) -> str:
    return f"{result.address}: herdrmap links removed"


def add_link_commands(
    app: typer.Typer,
    branch_reader: BranchReader,
    open_host: Callable[[typer.Context], TerminalHost],
) -> None:
    """`herdrmap link`, `herdrmap unlink` and `herdrmap start`: the only commands that change
    the host."""

    @app.command("link")
    def link_command(
        context: typer.Context,
        session: str = typer.Argument(..., help="The session: an address or exact name."),
        to: str | None = typer.Option(
            None, "--to", help="Its orchestrator: an address or exact name."
        ),
        thread: str | None = typer.Option(None, "--thread", help=_THREAD_HELP),
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
    ) -> None:
        """Record a session's orchestrator, its Inbox thread, or both; an orchestrator wins
        over the host's parent. With only --thread, its orchestrator links stay as they are."""
        checked_thread = _checked_thread(thread)
        if to is None:
            if checked_thread is None:
                context.fail("give --to, --thread or both")
            only_thread = checked_thread
            result = _run(
                lambda: link_thread(
                    open_host(context),
                    branch_reader,
                    session_selector=session,
                    thread=only_thread,
                )
            )
        else:
            orchestrator = to
            result = _run(
                lambda: link(
                    open_host(context),
                    branch_reader,
                    session_selector=session,
                    target_selector=orchestrator,
                    thread=checked_thread,
                )
            )
        typer.echo(result.model_dump_json(indent=2) if as_json else _link_text(result))

    @app.command("unlink")
    def unlink_command(
        context: typer.Context,
        session: str = typer.Argument(..., help="The session: an address or exact name."),
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
    ) -> None:
        """Remove a session's herdrmap links (orchestrator and Inbox thread)."""
        result = _run(lambda: unlink(open_host(context), branch_reader, session_selector=session))
        typer.echo(result.model_dump_json(indent=2) if as_json else _unlink_text(result))

    @app.command("start")
    def start_command(
        context: typer.Context,
        name: str = typer.Argument(..., help="The new terminal's name: 1-32 of a-z 0-9 - _."),
        command: list[str] = typer.Argument(..., help="The command to run, after --."),
        under: str = typer.Option(..., "--under", help="Its orchestrator: an address or name."),
        cwd: str | None = typer.Option(
            None, "--cwd", help="Its folder (default: the orchestrator's)."
        ),
        thread: str | None = typer.Option(None, "--thread", help=_THREAD_HELP),
        end_with_orchestrator: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False,
            "--end-with-orchestrator",
            help="End it when the orchestrator's program ends (default: it keeps running).",
        ),
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
    ) -> None:
        """Start a stream under an orchestrator; it keeps running when the orchestrator ends."""
        if not is_valid_name(name):
            raise typer.BadParameter(
                f"{name!r}: a name is 1-32 characters of a-z 0-9 - _", param_hint="NAME"
            )
        checked_thread = _checked_thread(thread)
        result: StartResult = _run(
            lambda: start(
                open_host(context),
                branch_reader,
                name=name,
                orchestrator_selector=under,
                cwd=cwd,
                argv=command,
                thread=checked_thread,
                outlive_orchestrator=not end_with_orchestrator,
            )
        )
        typer.echo(result.model_dump_json(indent=2) if as_json else result.address)
