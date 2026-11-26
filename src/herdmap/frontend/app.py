from __future__ import annotations

from collections.abc import Callable, Mapping
from enum import IntEnum
from typing import NoReturn

import typer

from herdmap.backend.graph import read_graph
from herdmap.backend.herd_map import read_map, show
from herdmap.core.errors import AmbiguousSelectorError, HostError, SelectorNotFoundError
from herdmap.core.models import SessionGraph
from herdmap.core.seams import AttentionSource, BranchReader, TerminalHost
from herdmap.data.attention import ATTENTION_SOURCES, DEFAULT_ATTENTION_SOURCE
from herdmap.data.git import GitBranchReader
from herdmap.data.hosts import DEFAULT_HOST, HOSTS
from herdmap.frontend.page import create_page_server, page_html, serve_until_interrupted
from herdmap.frontend.render import map_text, show_text
from herdmap.utils.config import ATTENTION_ENV, HOST_ENV, PAGE_BIND_ADDRESS, PAGE_DEFAULT_PORT
from herdmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_JSON_HELP = "Print JSON (schema in README)."


class ExitCode(IntEnum):
    # Documented in README.md. The codes avoid 1 (an unexpected Python error) and 2 (Typer's
    # usage errors, such as a bad option or an unknown --host).
    OK = 0
    HOST_FAILED = 3
    NOT_FOUND = 4
    AMBIGUOUS = 5
    PORT_UNAVAILABLE = 6


def _fail(message: str, exit_code: ExitCode) -> NoReturn:
    typer.echo(f"herdmap: {message}", err=True)
    raise typer.Exit(exit_code)


def _host(context: typer.Context) -> TerminalHost:
    open_host: Callable[[], TerminalHost] = context.obj
    return open_host()


def _add_map_command(app: typer.Typer, branch_reader: BranchReader) -> None:
    @app.command("map")
    def map_command(
        context: typer.Context,
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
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


def _add_show_command(app: typer.Typer, branch_reader: BranchReader) -> None:
    @app.command("show")
    def show_command(
        context: typer.Context,
        selector: str = typer.Argument(..., help="A project label, session address or name."),
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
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


def _add_page_command(
    app: typer.Typer,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
) -> None:
    @app.command("page")
    def page_command(
        context: typer.Context,
        port: int = typer.Option(
            PAGE_DEFAULT_PORT, "--port", min=0, max=65535, help="Port on 127.0.0.1 (0: any)."
        ),
        once: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False, "--once", help="Print the page as one self-contained HTML file and exit."
        ),
        attention: str = typer.Option(
            default_attention_source,
            "--attention",
            envvar=ATTENTION_ENV,
            help=f"Where thread attention comes from: {', '.join(attention_sources)}.",
        ),
    ) -> None:
        """Serve the session graph as a page on 127.0.0.1 that refreshes itself."""
        if attention not in attention_sources:
            raise typer.BadParameter(
                f"unknown attention source {attention!r}; choose one of: "
                f"{', '.join(attention_sources)}",
                param_hint="--attention",
            )
        host = _host(context)
        attention_source = attention_sources[attention]()

        def load_graph() -> SessionGraph:
            return read_graph(host, branch_reader, attention_source)

        if once:
            try:
                graph = load_graph()
            except HostError as e:
                _fail(str(e), ExitCode.HOST_FAILED)
            typer.echo(page_html(graph, live=False))
            return
        try:
            server = create_page_server(load_graph, port)
        except OSError as e:
            _fail(f"cannot serve on {PAGE_BIND_ADDRESS}:{port}: {e}", ExitCode.PORT_UNAVAILABLE)
        bound_port = server.server_address[1]
        typer.echo(
            f"herdmap page on http://{PAGE_BIND_ADDRESS}:{bound_port}/ (Ctrl-C stops it)", err=True
        )
        serve_until_interrupted(server)


def create_app(
    *,
    hosts: Mapping[str, Callable[[], TerminalHost]],
    default_host: str,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
) -> typer.Typer:
    """The herdmap CLI, reading terminals from one of `hosts` (picked by --host) and, for the
    page, thread attention from one of `attention_sources` (picked by --attention)."""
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

    _add_map_command(app, branch_reader)
    _add_show_command(app, branch_reader)
    _add_page_command(app, branch_reader, attention_sources, default_attention_source)
    return app


app = create_app(
    hosts=HOSTS,
    default_host=DEFAULT_HOST,
    branch_reader=GitBranchReader(),
    attention_sources=ATTENTION_SOURCES,
    default_attention_source=DEFAULT_ATTENTION_SOURCE,
)
