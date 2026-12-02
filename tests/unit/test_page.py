from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager

import pytest
from herdrmap_fakes import RecordingHandler

from herdrmap.core.errors import HostError
from herdrmap.core.models import (
    Badge,
    BadgeTone,
    Card,
    CardKind,
    CardStatus,
    CardStatusKind,
    GraphProject,
    SessionGraph,
)
from herdrmap.frontend.page import create_page_server, page_html

_HOSTILE_TITLE = '</script><script>alert("owned")</script><img src=x onerror=alert(1)> & co'


def _card(address: str, title: str) -> Card:
    return Card(
        address=address,
        kind=CardKind.THREAD,
        title=title,
        agent="claude-code",
        model=None,
        status=CardStatus(kind=CardStatusKind.IDLE),
        unblocks=0,
        project="acme-shop",
        parent=None,
        depth=0,
        inbox_thread=None,
        attention=None,
    )


def _graph(title: str = "Ship the checkout flow.") -> SessionGraph:
    card = _card("t7", title)
    return SessionGraph(
        projects=[GraphProject(label="acme-shop", root="t7", cards=[card], edges=[])]
    )


def _embedded_graph(html: str) -> object:
    match = re.search(
        r'<script id="graph-data" type="application/json">(.*?)</script>', html, re.DOTALL
    )
    assert match is not None
    return json.loads(match.group(1))


def test_session_text_cannot_become_markup() -> None:
    html = page_html(_graph(_HOSTILE_TITLE), live=False)

    assert "<img" not in html
    assert 'alert("owned")' not in html
    assert html.count("</script>") == 3
    embedded = _embedded_graph(html)
    assert isinstance(embedded, dict)
    assert embedded["projects"][0]["cards"][0]["title"] == _HOSTILE_TITLE


@pytest.mark.parametrize("title", ["__SETTINGS__", "__GRAPH__ then __SETTINGS__"])
def test_slot_names_in_session_text_are_not_expanded(title: str) -> None:
    html = page_html(_graph(title), live=True)

    embedded = _embedded_graph(html)
    assert isinstance(embedded, dict)
    assert embedded["projects"][0]["cards"][0]["title"] == title
    settings = re.search(r'<script id="page-settings" type="application/json">(.*?)</script>', html)
    assert settings is not None
    assert json.loads(settings.group(1))["live"] is True


def test_the_page_loads_nothing_from_elsewhere() -> None:
    html = page_html(_graph(), live=True)

    assert "<script src" not in html
    assert "<link" not in html
    assert "https://" not in html
    assert "@import" not in html


def test_the_page_never_scales_cards_down() -> None:
    # A wide project wraps its cards onto more rows; nothing shrinks them to fit.
    html = page_html(_graph(), live=True)

    assert "scale(" not in html
    assert "style.transform" not in html
    assert "transform-origin" not in html


def test_the_page_wraps_cards_and_relays_out_on_width_changes() -> None:
    # Only the wiring can be checked from Python: the script packs cards into rows and redraws
    # when the page body's width changes. The visual layout itself is checked by rendering
    # screenshots of a made-up graph, not here.
    html = page_html(_graph(), live=True)

    assert "function packRows(" in html
    assert "new ResizeObserver(" in html
    assert ".observe(root)" in html


@contextmanager
def _serving(load_graph: Callable[[], SessionGraph]) -> Generator[str]:
    server = create_page_server(load_graph, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str, str]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers["Content-Type"], response.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers["Content-Type"], e.read().decode()


def test_the_server_binds_to_this_machine_only() -> None:
    server = create_page_server(_graph, 0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_graph_json_serves_the_typed_graph() -> None:
    with _serving(_graph) as base_url:
        status, content_type, body = _get(f"{base_url}/graph.json")

    assert (status, content_type) == (200, "application/json")
    document = json.loads(body)
    assert document["version"] == 3
    assert document["projects"][0]["cards"][0]["title"] == "Ship the checkout flow."
    assert document["standalone"] == []


def test_the_page_is_live_and_carries_the_current_graph() -> None:
    with _serving(_graph) as base_url:
        status, content_type, body = _get(f"{base_url}/")

    assert (status, content_type) == (200, "text/html; charset=utf-8")
    assert '"live": true' in body
    assert _embedded_graph(body) == json.loads(_graph().model_dump_json())


def test_a_host_failure_is_a_503_with_the_reason() -> None:
    def failing_graph() -> SessionGraph:
        raise HostError("hc not found")

    with _serving(failing_graph) as base_url:
        status, _content_type, body = _get(f"{base_url}/graph.json")
        page_status, _page_type, page = _get(f"{base_url}/")

    assert status == 503
    assert json.loads(body) == {"version": 3, "error": "hc not found"}
    assert page_status == 200
    assert "hc not found" in page


@pytest.mark.parametrize(
    "path, headers, expected_status",
    [
        ("/nowhere", {}, 404),
        ("/graph.json", {"Host": "attacker.example:80"}, 421),
        ("/graph.json", {"Host": "localhost"}, 200),
    ],
    ids=["unknown-path", "foreign-host-name", "localhost"],
)
def test_requests_outside_the_two_routes_are_refused(
    path: str, headers: dict[str, str], expected_status: int
) -> None:
    with _serving(_graph) as base_url:
        status, _content_type, _body = _get(f"{base_url}{path}", headers)

    assert status == expected_status


def test_only_requests_that_are_not_answered_200_are_logged() -> None:
    handler = RecordingHandler()
    page_logger = logging.getLogger("herdrmap.frontend.page")
    page_logger.addHandler(handler)
    try:
        with _serving(_graph) as base_url:
            for _ in range(3):
                _get(f"{base_url}/graph.json")
            _get(f"{base_url}/nowhere")
    finally:
        page_logger.removeHandler(handler)

    request_messages = [
        record.getMessage()
        for record in handler.records
        if record.getMessage().startswith("page request")
    ]
    assert request_messages == ["page request 'GET /nowhere HTTP/1.1' answered 404"]


def test_the_page_receives_the_full_title_and_the_badge_parts() -> None:
    title = "Ship the one-page checkout " * 8
    card = _card("t7", title).model_copy(
        update={
            "badges": [
                Badge(
                    label="checkout-flow \u00b7 2 uncommitted",
                    short="checkout-flow",
                    detail="2 uncommitted",
                    tone=BadgeTone.WARN,
                )
            ]
        }
    )
    graph = SessionGraph(
        projects=[GraphProject(label="acme-shop", root="t7", cards=[card], edges=[])]
    )

    document = _embedded_graph(page_html(graph, live=False))

    assert isinstance(document, dict)
    [embedded] = document["projects"][0]["cards"]
    assert embedded["title"] == title
    assert embedded["badges"] == [
        {
            "label": "checkout-flow \u00b7 2 uncommitted",
            "tone": "warn",
            "short": "checkout-flow",
            "detail": "2 uncommitted",
        }
    ]


def test_the_page_receives_home_bases_and_who_started_a_card() -> None:
    home_base = _card("t1", "Run the shop work").model_copy(
        update={"kind": CardKind.HEAD, "project": None}
    )
    started = _card("t7", "Ship the checkout flow.").model_copy(
        update={"parent": "t1", "started_by": _HOSTILE_TITLE}
    )
    graph = SessionGraph(
        home_bases=[home_base],
        projects=[GraphProject(label="acme-shop", root="t7", cards=[started], edges=[])],
    )

    html = page_html(graph, live=False)
    document = _embedded_graph(html)

    assert isinstance(document, dict)
    assert [card["address"] for card in document["home_bases"]] == ["t1"]
    assert document["projects"][0]["cards"][0]["started_by"] == _HOSTILE_TITLE
    assert "<img" not in html
    assert "graph.home_bases" in html
    assert "card.started_by" in html
