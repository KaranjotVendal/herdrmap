from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NoReturn

import typer

from herdrmap.backend.graph import read_graph
from herdrmap.backend.herd_map import read_map, show
from herdrmap.core.errors import AmbiguousSelectorError, HostError, SelectorNotFoundError
from herdrmap.core.exit_codes import ExitCode
from herdrmap.core.models import SessionGraph
from herdrmap.core.seams import AttentionSource, BranchReader, CommandContext, Plugin, TerminalHost
from herdrmap.data.attention import ATTENTION_SOURCES, DEFAULT_ATTENTION_SOURCE
from herdrmap.data.git import GitBranchReader
from herdrmap.data.hosts import DEFAULT_HOST, HOSTS
from herdrmap.data.plugins import load_plugins
from herdrmap.data.settings import read_settings
from herdrmap.frontend.link_commands import add_link_commands
from herdrmap.frontend.page import create_page_server, page_html, serve_until_interrupted
from herdrmap.frontend.render import folder_warnings, map_text, show_text
from herdrmap.utils.config import ATTENTION_ENV, HOST_ENV, PAGE_BIND_ADDRESS, PAGE_DEFAULT_PORT
from herdrmap.utils.logging import initialise_logger
from herdrmap.utils.text import terminal_safe

logger = initialise_logger(__name__)

_JSON_HELP = "Print JSON (schema in README)."
_NO_EXTRAS_HELP = "Skip plugin extras (faster; sessions keep an empty extras)."


_BUILT_IN_COMMANDS = frozenset({"map", "show", "page", "link", "unlink", "start"})


def _fail(message: str, exit_code: ExitCode) -> NoReturn:
    # The message can quote session names (an ambiguous selector's candidates).
    typer.echo(f"herdrmap: {terminal_safe(message)}", err=True)
    raise typer.Exit(exit_code)


def _attention_help(attention_sources: Mapping[str, Callable[[], AttentionSource]]) -> str:
    return f"Where thread attention comes from: {', '.join(attention_sources)}."


def _attention_source(
    attention_sources: Mapping[str, Callable[[], AttentionSource]], name: str
) -> AttentionSource:
    if name not in attention_sources:
        raise typer.BadParameter(
            f"unknown attention source {name!r}; choose one of: {', '.join(attention_sources)}",
            param_hint="--attention",
        )
    return attention_sources[name]()


def _echo_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        typer.echo(f"herdrmap: {warning}", err=True)


def _host(context: typer.Context) -> TerminalHost:
    command_context = context.find_object(CommandContext)
    if command_context is None:
        raise RuntimeError("herdrmap commands run under the root app, which sets CommandContext")
    return command_context.open_host()


def _add_map_command(
    app: typer.Typer,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
    plugins: list[Plugin],
) -> None:
    @app.command("map")
    def map_command(
        context: typer.Context,
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        include_other: bool = typer.Option(  # noqa: FBT001 - Typer, not a caller, passes CLI flags
            False, "--all", help="Also list terminals that are not agent sessions."
        ),
        no_extras: bool = typer.Option(False, "--no-extras", help=_NO_EXTRAS_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        attention: str = typer.Option(
            default_attention_source,
            "--attention",
            envvar=ATTENTION_ENV,
            help=_attention_help(attention_sources),
        ),
    ) -> None:
        """Show every project (orchestrator and streams) and the standalone sessions."""
        attention_source = _attention_source(attention_sources, attention)
        try:
            herd_map = read_map(
                _host(context),
                branch_reader,
                include_other=include_other,
                plugins=[] if no_extras else plugins,
                attention_source=attention_source,
                check_folders=True,
            )
        except HostError as e:
            _fail(str(e), ExitCode.HOST_FAILED)
        _echo_warnings(folder_warnings(herd_map))
        typer.echo(herd_map.model_dump_json(indent=2) if as_json else map_text(herd_map))


def _add_show_command(
    app: typer.Typer,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
    plugins: list[Plugin],
) -> None:
    @app.command("show")
    def show_command(
        context: typer.Context,
        selector: str = typer.Argument(..., help="A project label, session address or name."),
        as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        no_extras: bool = typer.Option(False, "--no-extras", help=_NO_EXTRAS_HELP),  # noqa: FBT001 - Typer, not a caller, passes CLI flags
        attention: str = typer.Option(
            default_attention_source,
            "--attention",
            envvar=ATTENTION_ENV,
            help=_attention_help(attention_sources),
        ),
    ) -> None:
        """Show one project or one session."""
        attention_source = _attention_source(attention_sources, attention)
        try:
            result = show(
                _host(context),
                branch_reader,
                selector,
                [] if no_extras else plugins,
                attention_source,
            )
        except HostError as e:
            _fail(str(e), ExitCode.HOST_FAILED)
        except SelectorNotFoundError as e:
            _fail(str(e), ExitCode.NOT_FOUND)
        except AmbiguousSelectorError as e:
            _fail(f"{e}: {', '.join(e.candidates)}", ExitCode.AMBIGUOUS)
        _echo_warnings(folder_warnings(result))
        typer.echo(result.model_dump_json(indent=2) if as_json else show_text(result))


def _add_page_command(
    app: typer.Typer,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
    plugins: list[Plugin],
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
            help=_attention_help(attention_sources),
        ),
    ) -> None:
        """Serve the session graph as a page on 127.0.0.1 that refreshes itself."""
        attention_source = _attention_source(attention_sources, attention)
        host = _host(context)

        def load_graph() -> SessionGraph:
            return read_graph(host, branch_reader, attention_source, plugins)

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
            f"herdrmap page on http://{PAGE_BIND_ADDRESS}:{bound_port}/ (Ctrl-C stops it)", err=True
        )
        serve_until_interrupted(server)


def create_app(
    *,
    hosts: Mapping[str, Callable[[], TerminalHost]],
    default_host: str,
    branch_reader: BranchReader,
    attention_sources: Mapping[str, Callable[[], AttentionSource]],
    default_attention_source: str,
    plugins: list[Plugin] | None = None,
) -> typer.Typer:
    """The herdrmap CLI, reading terminals from one of `hosts` (picked by --host) and, for the
    page, thread attention from one of `attention_sources` (picked by --attention). Each of
    `plugins` adds session extras, card badges and, when it has one, `herdrmap <name> ...`."""
    loaded_plugins = plugins or []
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
        context.obj = CommandContext(open_host=hosts[host])

    _add_map_command(
        app, branch_reader, attention_sources, default_attention_source, loaded_plugins
    )
    _add_show_command(
        app, branch_reader, attention_sources, default_attention_source, loaded_plugins
    )
    _add_page_command(
        app, branch_reader, attention_sources, default_attention_source, loaded_plugins
    )
    add_link_commands(app, branch_reader, _host)
    _add_plugin_commands(app, loaded_plugins)
    return app


def _add_plugin_commands(app: typer.Typer, plugins: list[Plugin]) -> None:
    # Each plugin's sub-app as `herdrmap <plugin name> ...`. One that fails to build, or whose
    # name is a built-in command, is left out with a warning.
    for plugin in plugins:
        if plugin.name in _BUILT_IN_COMMANDS:
            logger.warning(f"plugin {plugin.name!r} commands skipped: the name is a built-in")
            continue
        try:
            group = plugin.command_group()
        except Exception as e:  # noqa: BLE001 - a broken plugin must never stop herdrmap
            logger.warning(f"plugin {plugin.name!r} commands skipped: {e!r}")
            continue
        if group is not None:
            app.add_typer(group, name=plugin.name)


app = create_app(
    hosts=HOSTS,
    default_host=DEFAULT_HOST,
    branch_reader=GitBranchReader(),
    attention_sources=ATTENTION_SOURCES,
    default_attention_source=DEFAULT_ATTENTION_SOURCE,
    plugins=load_plugins(read_settings()),
)
