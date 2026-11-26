from __future__ import annotations

from collections.abc import Callable, Mapping
from enum import IntEnum
from typing import NoReturn

import typer

from herdmap.backend.herd_map import read_map, show
from herdmap.core.errors import AmbiguousSelectorError, HostError, SelectorNotFoundError
from herdmap.core.seams import BranchReader, TerminalHost
from herdmap.data.git import GitBranchReader
from herdmap.data.hosts import DEFAULT_HOST, HOSTS
from herdmap.frontend.render import map_text, show_text
from herdmap.utils.config import HOST_ENV
from herdmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


class ExitCode(IntEnum):
    # Documented in README.md. The codes avoid 1 (an unexpected Python error) and 2 (Typer's
    # usage errors, such as a bad option or an unknown --host).
    OK = 0
    HOST_FAILED = 3
    NOT_FOUND = 4
    AMBIGUOUS = 5


def _fail(message: str, exit_code: ExitCode) -> NoReturn:
    typer.echo(f"herdmap: {message}", err=True)
    raise typer.Exit(exit_code)


def _host(context: typer.Context) -> TerminalHost:
    open_host: Callable[[], TerminalHost] = context.obj
    return open_host()


def create_app(
    *,
    hosts: Mapping[str, Callable[[], TerminalHost]],
    default_host: str,
    branch_reader: BranchReader,
) -> typer.Typer:
    """The herdmap CLI, reading terminals from one of `hosts` (picked by --host)."""
    app = typer.Typer(
        no_args_is_help=True,
        add_completion=False,
        help="Map your coding-agent sessions into projects.",
    )

    @app.callback()
    def choose_host(
        context: typer.Context,
        host: str = typer.Option(
            default_host,
            "--host",
            envvar=HOST_ENV,
            help=f"Terminal host to read: {', '.join(hosts)}.",
        ),
    ) -> None:
        if host not in hosts:
            raise typer.BadParameter(
                f"unknown host {host!r}; choose one of: {', '.join(hosts)}", param_hint="--host"
            )
        context.obj = hosts[host]

    @app.command("map")
    def map_command(
        context: typer.Context,
        as_json: bool = typer.Option(False, "--json", help="Print JSON (schema in README)."),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        include_other: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False, "--all", help="Also list terminals that are not agent sessions."
        ),
    ) -> None:
        """Show every project (orchestrator and streams) and the standalone sessions."""
        try:
            herd_map = read_map(_host(context), branch_reader, include_other=include_other)
        except HostError as e:
            _fail(str(e), ExitCode.HOST_FAILED)
        typer.echo(herd_map.model_dump_json(indent=2) if as_json else map_text(herd_map))

    @app.command("show")
    def show_command(
        context: typer.Context,
        selector: str = typer.Argument(..., help="A project label, session address or name."),
        as_json: bool = typer.Option(False, "--json", help="Print JSON (schema in README)."),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
    ) -> None:
        """Show one project or one session."""
        try:
            result = show(_host(context), branch_reader, selector)
        except HostError as e:
            _fail(str(e), ExitCode.HOST_FAILED)
        except SelectorNotFoundError as e:
            _fail(str(e), ExitCode.NOT_FOUND)
        except AmbiguousSelectorError as e:
            _fail(f"{e}: {', '.join(e.candidates)}", ExitCode.AMBIGUOUS)
        typer.echo(result.model_dump_json(indent=2) if as_json else show_text(result))

    return app


app = create_app(hosts=HOSTS, default_host=DEFAULT_HOST, branch_reader=GitBranchReader())
