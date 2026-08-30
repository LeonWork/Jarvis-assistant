"""WebSocket auth: token transport (header vs query) and the CSWSH origin gate.

Covers the 2026-07-10 audit fix (commit c2e21b0, which shipped without tests)
plus the X-Jarvis-Token header migration.

DANGER — why the JARVIS_PORT dance below exists:
web/server.py calls _free_port_if_stale() at MODULE IMPORT (server.py:90). That
function SIGTERMs whatever process is listening on JARVIS_PORT so a launchd
relaunch can reclaim the socket. Importing this module with the default port
therefore KILLS THE RUNNING JARVIS — a real hazard that has bitten before.
Pointing JARVIS_PORT at an unused port first makes the reclaim a no-op: the probe
bind succeeds, the function returns immediately, and nothing is signalled.

No Anthropic/LLM call is made here; only pure auth predicates are exercised.
"""

from __future__ import annotations

import os
import socket

import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# MUST happen before `import web.server`. See the module docstring.
os.environ["JARVIS_PORT"] = str(_free_port())

srv = pytest.importorskip("web.server")


class FakeWS:
    """Minimal stand-in for starlette's WebSocket handshake surface."""

    def __init__(self, headers: dict | None = None, query: dict | None = None):
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.query_params = query or {}


TOKEN = srv.JARVIS_API_TOKEN
LAN = "192.168.1.50"
LOOPBACK = "127.0.0.1"


# ── _ws_token: transport selection ────────────────────────────

def test_token_read_from_header():
    ws = FakeWS(headers={"X-Jarvis-Token": "abc"})
    assert srv._ws_token(ws) == "abc"


def test_query_param_token_is_ignored():
    """The legacy ?token= transport is GONE, not merely unused. Asserting the
    removal directly is the point: 'nothing sends it any more' would still pass
    if the code path were left in place."""
    ws = FakeWS(query={"token": "abc"})
    assert srv._ws_token(ws) is None


def test_query_param_does_not_interfere_with_header():
    ws = FakeWS(headers={"X-Jarvis-Token": "from-header"}, query={"token": "from-query"})
    assert srv._ws_token(ws) == "from-header"


def test_token_absent_returns_none():
    assert srv._ws_token(FakeWS()) is None


# ── End-to-end authorisation via each transport ───────────────

def test_lan_client_authorized_by_header():
    ws = FakeWS(headers={"X-Jarvis-Token": TOKEN})
    assert srv._ws_authorized(LAN, None, srv._ws_token(ws)) is True


def test_lan_client_rejected_when_valid_token_only_in_query_param():
    """A CORRECT token in the query string must now fail. This is the sharp edge
    of the removal: the credential is right, the transport is not."""
    ws = FakeWS(query={"token": TOKEN})
    assert srv._ws_authorized(LAN, None, srv._ws_token(ws)) is False


def test_lan_client_rejected_with_wrong_token_in_header():
    ws = FakeWS(headers={"X-Jarvis-Token": "not-the-token"})
    assert srv._ws_authorized(LAN, None, srv._ws_token(ws)) is False


def test_lan_client_rejected_with_no_token():
    assert srv._ws_authorized(LAN, None, srv._ws_token(FakeWS())) is False


# ── CSWSH regression guard (the c2e21b0 fix) ──────────────────

def test_browser_from_evil_origin_rejected_even_on_loopback():
    """The hole c2e21b0 closed: a page on any site can open ws://localhost:8000,
    and the connection arrives from 127.0.0.1. Without the origin gate the
    loopback exemption would authorize it."""
    ws = FakeWS(headers={"origin": "https://evil.example.com"})
    assert srv._ws_authorized(LOOPBACK, "https://evil.example.com", srv._ws_token(ws)) is False


def test_hud_origin_allowed_on_loopback_without_token():
    assert srv._ws_authorized(LOOPBACK, "http://localhost:8000", None) is True


def test_native_local_client_without_origin_allowed():
    """curl/python on the box send no Origin and are not browsers."""
    assert srv._ws_authorized(LOOPBACK, None, None) is True


def test_valid_token_beats_evil_origin():
    """A correct shared secret authorizes regardless of Origin — that is the
    documented precedence, and it is what lets the native app connect."""
    assert srv._ws_authorized(LAN, "https://evil.example.com", TOKEN) is True


# ── HTTP predicate parity ─────────────────────────────────────

def test_http_loopback_exempt_from_token():
    assert srv._request_authorized(LOOPBACK, None) is True


def test_http_lan_requires_token():
    assert srv._request_authorized(LAN, None) is False
    assert srv._request_authorized(LAN, TOKEN) is True


def test_no_route_hardcodes_a_loopback_host_into_the_auth_check():
    """Guard against vacuous auth: passing a literal '127.0.0.1' to
    _request_authorized() hits the _LOCAL_HOSTS exemption, so the check passes
    unconditionally no matter what token is supplied — a control that reads like
    auth while rejecting nothing.

    /api/screen/snapshot did exactly this until 2026-07-20. Scanning the whole
    module rather than that one route, because the failure mode is the pattern,
    not the location, and the next instance will be somewhere else.
    """
    import ast
    import inspect

    # Parse rather than grep: a text scan also matches the prose in
    # screen_snapshot's docstring that documents this very removal.
    tree = ast.parse(inspect.getsource(srv))
    loopback = srv._LOCAL_HOSTS
    offenders = []

    for node in ast.walk(tree):
        # host = "127.0.0.1"
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "host"
                    and isinstance(node.value, ast.Constant)
                    and node.value.value in loopback
                ):
                    offenders.append(f"line {node.lineno}: host = {node.value.value!r}")
        # _request_authorized(host="127.0.0.1", ...) / positional literal
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if fn in ("_request_authorized", "_ws_authorized"):
                literals = [
                    a.value for a in node.args
                    if isinstance(a, ast.Constant) and a.value in loopback
                ] + [
                    k.value.value for k in node.keywords
                    if isinstance(k.value, ast.Constant) and k.value.value in loopback
                ]
                if literals:
                    offenders.append(f"line {node.lineno}: auth call with literal {literals}")

    assert not offenders, (
        f"hardcoded loopback host in auth: {offenders} — "
        "auth must use the real client host (request.client.host)"
    )


def test_screen_snapshot_takes_no_token_param():
    """The route's `token` query param was removed with the vacuous check.
    Query-string auth is gone from the middleware, so a token param here could
    not work even if the check were real."""
    import inspect

    assert "token" not in inspect.signature(srv.screen_snapshot).parameters


def test_http_middleware_reads_header_only():
    """Guards the middleware's transport choice at server.py:_http_token_guard.
    The predicate above is transport-agnostic, so without this the HTTP half of
    the query-param removal would be untested."""
    import inspect

    src = inspect.getsource(srv._http_token_guard)
    assert 'headers.get("x-jarvis-token")' in src
    assert "query_params" not in src
