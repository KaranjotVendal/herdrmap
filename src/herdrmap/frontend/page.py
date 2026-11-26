from __future__ import annotations

import json
import re
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import ClassVar

from herdrmap.core.errors import HostError
from herdrmap.core.models import JSON_SCHEMA_VERSION, SessionGraph
from herdrmap.utils.config import PAGE_BIND_ADDRESS, PAGE_REFRESH_SECONDS
from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_TEMPLATE_NAME = "page_template.html"
_GRAPH_SLOT = "__GRAPH__"
_SETTINGS_SLOT = "__SETTINGS__"
_TEMPLATE_SLOTS = re.compile(f"{_GRAPH_SLOT}|{_SETTINGS_SLOT}")
_PAGE_PATHS = frozenset({"/", "/index.html"})
_GRAPH_PATH = "/graph.json"
_LOCAL_HOST_NAMES = frozenset({PAGE_BIND_ADDRESS, "localhost"})
# The page loads nothing from anywhere: its script and styles are inline, and it only fetches
# /graph.json from the server that sent it.
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'none'; base-uri 'none'; form-action 'none'"
)
# Characters that could end the <script> block a JSON document is embedded in, written as
# JSON escapes (which decode to the same text).
_SCRIPT_SAFE_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"}


def _script_safe(json_text: str) -> str:
    for character, escape in _SCRIPT_SAFE_ESCAPES.items():
        json_text = json_text.replace(character, escape)
    return json_text


def page_html(graph: SessionGraph | None, *, live: bool, problem: str | None = None) -> str:
    """The self-contained page. Session text (titles, names) only reaches the page as embedded
    JSON that the script draws with textContent, so it can never become markup. A live page
    re-fetches graph.json from its server; a snapshot (live False) never fetches."""
    template = files("herdrmap.frontend").joinpath(_TEMPLATE_NAME).read_text(encoding="utf-8")
    graph_json = graph.model_dump_json() if graph is not None else "null"
    settings = {"live": live, "refresh_seconds": PAGE_REFRESH_SECONDS, "problem": problem}
    slot_values = {
        _GRAPH_SLOT: _script_safe(graph_json),
        _SETTINGS_SLOT: _script_safe(json.dumps(settings)),
    }
    # One pass over the template only: slot names inside the data are never expanded.
    return _TEMPLATE_SLOTS.sub(lambda slot: slot_values[slot.group(0)], template)


def _error_json(message: str) -> str:
    return json.dumps({"version": JSON_SCHEMA_VERSION, "error": message})


class _PageHandler(BaseHTTPRequestHandler):
    # GET / (the page) and GET /graph.json (the graph), each read fresh from the host through
    # `load_graph`, which create_page_server sets on a subclass.
    load_graph: ClassVar[Callable[[], SessionGraph]]

    def do_GET(self) -> None:
        if not self._from_this_machine():
            self._send(HTTPStatus.MISDIRECTED_REQUEST, "text/plain", "unknown host name")
            return
        path = self.path.partition("?")[0]
        if path in _PAGE_PATHS:
            self._send_page()
        elif path == _GRAPH_PATH:
            self._send_graph()
        else:
            self._send(HTTPStatus.NOT_FOUND, "text/plain", "not found")

    def _from_this_machine(self) -> bool:
        # Only requests addressed to this machine by name: a page on another site that
        # points a name of its own at 127.0.0.1 (DNS rebinding) is refused.
        host_header = self.headers.get("Host", "")
        host_name = host_header.rpartition(":")[0] or host_header
        return host_name in _LOCAL_HOST_NAMES

    def _send_page(self) -> None:
        try:
            html = page_html(self.load_graph(), live=True)
        except HostError as e:
            logger.warning(f"page: host could not be read: {e}")
            html = page_html(None, live=True, problem=str(e))
        self._send(HTTPStatus.OK, "text/html; charset=utf-8", html)

    def _send_graph(self) -> None:
        try:
            body = self.load_graph().model_dump_json()
        except HostError as e:
            logger.warning(f"graph.json: host could not be read: {e}")
            self._send(HTTPStatus.SERVICE_UNAVAILABLE, "application/json", _error_json(str(e)))
            return
        self._send(HTTPStatus.OK, "application/json", body)

    def _send(self, status: HTTPStatus, content_type: str, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(encoded)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # An open page asks every few seconds, so successful requests are not logged; refused
        # or failed ones are.
        if str(code) != str(HTTPStatus.OK.value):
            logger.info(f"page request {self.requestline!r} answered {code}")

    def log_message(self, format: str, *args: object) -> None:
        logger.debug(f"page server: {format % args}")


def create_page_server(load_graph: Callable[[], SessionGraph], port: int) -> ThreadingHTTPServer:
    """A page server bound to 127.0.0.1 only (port 0 picks a free port). Raises OSError when
    the port cannot be bound. The caller runs serve_forever and closes it."""
    handler = type("BoundPageHandler", (_PageHandler,), {"load_graph": staticmethod(load_graph)})
    server = ThreadingHTTPServer((PAGE_BIND_ADDRESS, port), handler)
    server.daemon_threads = True
    return server


def serve_until_interrupted(server: ThreadingHTTPServer) -> None:
    # Serve until Ctrl-C, then release the port.
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.debug("page server stopped by Ctrl-C")
    finally:
        server.server_close()
