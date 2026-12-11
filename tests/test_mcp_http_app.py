"""The assembled ASGI application: it starts, it reports health, and it answers its host.

The host check here is not pedantry. The SDK enables DNS-rebinding protection by
default and allows no hostname, so a deployed server that does not name its own
public host refuses every request with HTTP 421 - a status almost nothing
surfaces usefully, and which looks like the server being down rather than
misconfigured. This was found by a smoke test, not by reading the code.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

import euroleague.mcp.http_app as http_app
from euroleague.mcp.http_app import (
    ANONYMOUS_SUBJECT,
    CORS_ALLOW_HEADERS,
    CORS_ALLOW_METHODS,
    CORS_EXPOSE_HEADERS,
    PUBLIC_SITE_URL,
    _call_record,
    auth_from_env,
    build_app,
    caller_subject,
    run_with_row_budget,
)
from euroleague.mcp.oauth_proxy import oauth_proxy_routes
from euroleague.mcp.ratelimit import RequestCap
from euroleague.mcp.row_budget import DailyRowBudget, InMemoryUsageStore, PostgresUsageStore

HOST = "testserver"


def _runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    raise AssertionError("no test in this module should reach the database")


def test_the_app_builds() -> None:
    assert build_app(_runner) is not None


def test_healthz_reports_status_version_and_tool_count() -> None:
    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["name"] == "euroleague-analytics"
    assert body["tools"] == 17
    assert body["version"]


def test_healthz_names_a_version_so_a_report_can_identify_what_served_it() -> None:
    from euroleague.mcp.identity import SERVER_INFO

    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        response = client.get("/healthz")
    assert response.json()["version"] == SERVER_INFO["version"]


def test_a_named_host_is_not_rejected() -> None:
    """The 421 regression: naming the host must make the MCP endpoint reachable."""
    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert response.status_code != 421, "the server refused its own configured hostname"


def test_an_unnamed_host_is_refused() -> None:
    """Protection stays on: a host we did not name must not be served."""
    with TestClient(build_app(_runner, allowed_hosts=["euroleague.example.com"])) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert response.status_code == 421


@pytest.mark.parametrize("path", ["/healthz"])
def test_health_needs_no_authentication(path: str) -> None:
    """A platform health check cannot present a token, so this route must stay open."""
    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        assert client.get(path).status_code == 200


def test_the_app_accepts_a_request_cap() -> None:
    assert build_app(_runner, allowed_hosts=[HOST], cap=RequestCap()) is not None


def test_an_unidentified_caller_falls_back_to_one_shared_bucket() -> None:
    """Outside a request there is no token, and an unknown caller must not get its own
    allowance - that would let the cap be sidestepped by not authenticating."""
    assert caller_subject() == ANONYMOUS_SUBJECT


def test_caller_subject_prefers_token_subject_over_shared_client_id() -> None:
    """Two users sharing a public PKCE client_id must resolve to distinct subjects."""
    alice_token = AccessToken(
        token="tok-alice",
        client_id="shared-pkce-client",
        scopes=["read:warehouse"],
        subject="auth0|alice",
        claims={"azp": "shared-pkce-client", "sub": "auth0|alice"},
    )
    bob_token = AccessToken(
        token="tok-bob",
        client_id="shared-pkce-client",
        scopes=["read:warehouse"],
        subject="auth0|bob",
        claims={"azp": "shared-pkce-client", "sub": "auth0|bob"},
    )
    m2m_token = AccessToken(
        token="tok-m2m",
        client_id="m2m-client",
        scopes=["read:warehouse"],
        subject=None,
    )
    empty_token = AccessToken(
        token="tok-empty",
        client_id="",
        scopes=[],
        subject=None,
    )

    reset = auth_context_var.set(AuthenticatedUser(alice_token))
    try:
        assert caller_subject() == "auth0|alice"
    finally:
        auth_context_var.reset(reset)

    reset = auth_context_var.set(AuthenticatedUser(bob_token))
    try:
        assert caller_subject() == "auth0|bob"
    finally:
        auth_context_var.reset(reset)

    reset = auth_context_var.set(AuthenticatedUser(m2m_token))
    try:
        assert caller_subject() == "m2m-client"
    finally:
        auth_context_var.reset(reset)

    reset = auth_context_var.set(AuthenticatedUser(empty_token))
    try:
        assert caller_subject() == ANONYMOUS_SUBJECT
    finally:
        auth_context_var.reset(reset)


def _extract_mcp_payload(response: Any) -> dict[str, Any]:
    """Decode a Streamable HTTP response whether JSON or SSE framed."""
    content_type = response.headers.get("content-type", "")
    if "application/json" in content_type:
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    raise AssertionError(f"Could not parse MCP response: {response.text!r}")


def test_users_sharing_a_client_id_get_independent_rate_limits_and_row_budgets() -> None:
    """Regression: shared client_id/azp must not collapse distinct users into one bucket."""
    shared_client_id = "shared-pkce-client"
    tokens = {
        "alice-jwt": AccessToken(
            token="alice-jwt",
            client_id=shared_client_id,
            scopes=["read:warehouse"],
            subject="auth0|alice",
            claims={"azp": shared_client_id, "sub": "auth0|alice"},
        ),
        "bob-jwt": AccessToken(
            token="bob-jwt",
            client_id=shared_client_id,
            scopes=["read:warehouse"],
            subject="auth0|bob",
            claims={"azp": shared_client_id, "sub": "auth0|bob"},
        ),
    }

    class _StubVerifier:
        async def verify_token(self, token: str) -> AccessToken | None:
            return tokens.get(token)

    def _ok_runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "seasons": [],
            "data_coverage": {},
            "row_count": 2,
            "total_available": 2,
            "next_offset": None,
            "truncated": False,
        }

    _, auth_settings = auth_from_env(dict(AUTH_ENVIRONMENT))
    store = InMemoryUsageStore()
    budget = DailyRowBudget(
        store,
        daily_limit=3,
        maximum_response_rows=2,
        now=lambda: datetime(2026, 12, 11, tzinfo=UTC),
    )
    now_seconds = [100.0]
    cap = RequestCap(limit=1, window_seconds=60.0, clock=lambda: now_seconds[0])
    app = build_app(
        _ok_runner,
        verifier=_StubVerifier(),
        auth_settings=auth_settings,
        allowed_hosts=[HOST],
        cap=cap,
        row_budget=budget,
    )

    def _call_describe(client: TestClient, bearer: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json, text/event-stream",
        }
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
            headers=headers,
        )
        assert init.status_code == 200
        session_id = init.headers.get("mcp-session-id")
        call_headers = dict(headers)
        if session_id:
            call_headers["mcp-session-id"] = session_id
        call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "el_describe_warehouse", "arguments": {}},
            },
            headers=call_headers,
        )
        assert call.status_code == 200
        return _extract_mcp_payload(call)["result"]

    with TestClient(app) as client:
        alice_first = _call_describe(client, "alice-jwt")
        assert alice_first["isError"] is False
        assert alice_first["structuredContent"]["row_budget"]["remaining_rows"] == 1

        # Alice is now at her 1-call rate limit; a second call from Alice is refused.
        alice_rate_limited = _call_describe(client, "alice-jwt")
        assert alice_rate_limited["isError"] is True
        assert "wait" in alice_rate_limited["content"][0]["text"].lower()

        # Bob shares the same client_id/azp but has a different sub, so he has his
        # own fresh rate-limit window AND his own full daily row budget.
        bob_first = _call_describe(client, "bob-jwt")
        assert bob_first["isError"] is False
        assert bob_first["structuredContent"]["row_budget"]["remaining_rows"] == 1

        # Advance past the rate-limit window: Alice now hits her daily row budget
        # (2 used + 2 max reservation > 3 daily_limit), proving her row budget is
        # exhausted independently while Bob's earlier call succeeded.
        now_seconds[0] = 200.0
        alice_budget_exhausted = _call_describe(client, "alice-jwt")
        assert alice_budget_exhausted["isError"] is True
        assert "daily" in alice_budget_exhausted["content"][0]["text"].lower()

    usage_date = datetime(2026, 12, 11, tzinfo=UTC).date()
    assert store._usage[("auth0|alice", usage_date)] == 2
    assert store._usage[("auth0|bob", usage_date)] == 2
    assert (shared_client_id, usage_date) not in store._usage


def test_a_logged_tool_call_records_no_arguments_and_no_payload() -> None:
    """The arguments name the players and teams a tester asked about.

    Logging them would turn an operational record into a record of what each
    person was researching, which is not what it is for.
    """
    record = _call_record("el_get_game", "ok", time.monotonic())
    assert set(record) == {"tool", "outcome", "ms"}
    assert record["tool"] == "el_get_game"
    assert record["outcome"] == "ok"


def test_a_logged_tool_call_reports_a_non_negative_duration() -> None:
    assert _call_record("el_get_game", "ok", time.monotonic())["ms"] >= 0


def test_a_failed_call_logs_the_exception_type_and_not_its_message() -> None:
    """Query errors quote the caller's arguments back at them.

    `queries.py` raises messages like "must be true or false, not {value!r}",
    so logging the message would record what a tester was asking about. The
    class name says what went wrong without saying what was asked.
    """
    record = _call_record("el_get_game", "error", time.monotonic(), "ValueError")
    assert record["error_type"] == "ValueError"
    assert set(record) == {"tool", "outcome", "ms", "error_type"}


def test_a_successful_call_records_no_error_type() -> None:
    assert "error_type" not in _call_record("el_get_game", "ok", time.monotonic())


def test_the_http_tool_path_charges_the_callers_row_budget_after_the_query() -> None:
    calls: list[str] = []

    class Budget:
        def run(self, subject: str, query: Any) -> dict[str, Any]:
            calls.append(subject)
            response = query()
            response["row_budget"] = {"remaining_rows": 49_999}
            return response

    response = run_with_row_budget(
        Budget(),
        "client-123",
        lambda arguments: {"row_count": 1, "arguments": arguments},
        {"season": "E2024"},
    )

    assert calls == ["client-123"]
    assert response["arguments"] == {"season": "E2024"}
    assert response["row_budget"]["remaining_rows"] == 49_999


def test_an_authenticated_http_server_builds_a_durable_row_budget_from_its_identity_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = object()
    seen: list[object] = []

    def configured_store(values: object) -> object:
        seen.append(values)
        return sentinel

    monkeypatch.setattr(http_app, "postgres_usage_store_from_env", configured_store)

    _, auth_settings = auth_from_env(
        {
            "MCP_ISSUER_URL": "https://issuer.example.com",
            "MCP_RESOURCE_URL": "https://warehouse.example.com/mcp",
            "MCP_INTROSPECTION_URL": "https://issuer.example.com/introspect",
            "MCP_CLIENT_ID": "client-id",
            "MCP_CLIENT_SECRET": "client-secret",
            "MCP_USAGE_DATABASE_URL": "postgresql://el_usage_writer:writer-secret@example.com:5432/postgres",
        }
    )
    assert build_app(_runner, allowed_hosts=[HOST], auth_settings=auth_settings) is not None
    assert seen


AUTH_ENVIRONMENT = {
    "MCP_ISSUER_URL": "https://issuer.example.com",
    "MCP_RESOURCE_URL": "https://warehouse.example.com/mcp",
    "MCP_INTROSPECTION_URL": "https://issuer.example.com/introspect",
    "MCP_CLIENT_ID": "client-id",
    "MCP_CLIENT_SECRET": "client-secret",
    "MCP_USAGE_DATABASE_URL": "postgresql://el_usage_writer:writer-secret@example.com:5432/postgres",
}


def test_the_advertised_authorization_server_is_the_provider_by_default() -> None:
    """With no registration shim configured, discovery points straight at the provider."""
    _, auth_settings = auth_from_env(dict(AUTH_ENVIRONMENT))

    assert str(auth_settings.issuer_url).rstrip("/") == "https://issuer.example.com"


def test_the_advertised_authorization_server_becomes_this_server_when_the_shim_is_on() -> None:
    """A URL-only client must be sent to our registration endpoint, not the provider's.

    The provider's registration endpoint answers 400 by design. Advertising it is
    what makes ChatGPT fail before a human sees a login screen.
    """
    verifier, auth_settings = auth_from_env(
        dict(AUTH_ENVIRONMENT, MCP_OAUTH_PROXY_CLIENT_ID="shared-client-id")
    )

    assert str(auth_settings.issuer_url).rstrip("/") == "https://warehouse.example.com"
    # The tokens still come from the provider, so the check on them must not move.
    assert verifier.issuer_url == "https://issuer.example.com"


def test_root_redirects_to_public_site_without_authentication() -> None:
    verifier, auth_settings = auth_from_env(dict(AUTH_ENVIRONMENT))
    app = build_app(
        _runner,
        verifier=verifier,
        auth_settings=auth_settings,
        allowed_hosts=[HOST],
        row_budget=DailyRowBudget(InMemoryUsageStore()),
    )
    with TestClient(app) as client:
        response = client.get("/", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == PUBLIC_SITE_URL


def test_root_protected_resource_metadata_alias_matches_mcp_path_and_sets_cors() -> None:
    verifier, auth_settings = auth_from_env(dict(AUTH_ENVIRONMENT))
    app = build_app(
        _runner,
        verifier=verifier,
        auth_settings=auth_settings,
        allowed_hosts=[HOST],
        row_budget=DailyRowBudget(InMemoryUsageStore()),
    )
    with TestClient(app) as client:
        root_prm = client.get("/.well-known/oauth-protected-resource")
        mcp_prm = client.get("/.well-known/oauth-protected-resource/mcp")

    assert root_prm.status_code == 200
    assert mcp_prm.status_code == 200
    assert root_prm.json() == mcp_prm.json()
    for resp in (root_prm, mcp_prm):
        assert resp.headers.get_list("access-control-allow-origin") == ["*"]
        assert resp.headers["access-control-expose-headers"] == CORS_EXPOSE_HEADERS


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/oauth/register",
        "/oauth/token",
    ],
)
def test_cors_options_preflight_succeeds_before_auth_with_required_headers(path: str) -> None:
    verifier, auth_settings = auth_from_env(
        dict(AUTH_ENVIRONMENT, MCP_OAUTH_PROXY_CLIENT_ID="shared-client-id")
    )
    proxy_routes = oauth_proxy_routes(
        dict(AUTH_ENVIRONMENT, MCP_OAUTH_PROXY_CLIENT_ID="shared-client-id"),
        fetch_metadata=lambda _: {
            "authorization_endpoint": "https://issuer.example.com/authorize",
            "token_endpoint": "https://issuer.example.com/oauth/token",
            "jwks_uri": "https://issuer.example.com/.well-known/jwks.json",
        },
    )
    app = build_app(
        _runner,
        verifier=verifier,
        auth_settings=auth_settings,
        allowed_hosts=[HOST],
        row_budget=DailyRowBudget(InMemoryUsageStore()),
        custom_routes=proxy_routes,
    )
    with TestClient(app) as client:
        response = client.options(
            path,
            headers={
                "Origin": "https://claude.ai",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type",
            },
        )

    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == "*"
    assert response.headers["access-control-allow-methods"] == CORS_ALLOW_METHODS
    assert response.headers["access-control-allow-headers"] == CORS_ALLOW_HEADERS
    assert response.headers["access-control-expose-headers"] == CORS_EXPOSE_HEADERS


def test_cors_headers_appear_on_401_mcp_and_oauth_proxy_responses() -> None:
    verifier, auth_settings = auth_from_env(
        dict(AUTH_ENVIRONMENT, MCP_OAUTH_PROXY_CLIENT_ID="shared-client-id")
    )

    async def stub_post_token(url: str, form: dict[str, str]) -> tuple[int, str, str]:
        return 200, '{"access_token":"tok"}', "application/json"

    proxy_routes = oauth_proxy_routes(
        dict(AUTH_ENVIRONMENT, MCP_OAUTH_PROXY_CLIENT_ID="shared-client-id"),
        fetch_metadata=lambda _: {
            "authorization_endpoint": "https://issuer.example.com/authorize",
            "token_endpoint": "https://issuer.example.com/oauth/token",
            "jwks_uri": "https://issuer.example.com/.well-known/jwks.json",
        },
        post_token=stub_post_token,
    )
    app = build_app(
        _runner,
        verifier=verifier,
        auth_settings=auth_settings,
        allowed_hosts=[HOST],
        row_budget=DailyRowBudget(InMemoryUsageStore()),
        custom_routes=proxy_routes,
    )
    with TestClient(app) as client:
        unauth_mcp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Origin": "https://claude.ai",
            },
        )
        reg = client.post(
            "/oauth/register",
            json={"redirect_uris": ["https://claude.ai/callback"]},
            headers={"Origin": "https://claude.ai"},
        )
        tok = client.post(
            "/oauth/token",
            data={"grant_type": "authorization_code", "code": "abc"},
            headers={"Origin": "https://claude.ai"},
        )

    assert unauth_mcp.status_code == 401
    assert reg.status_code == 201
    assert tok.status_code == 200
    for resp in (unauth_mcp, reg, tok):
        assert resp.headers["access-control-allow-origin"] == "*"
        assert resp.headers["access-control-expose-headers"] == CORS_EXPOSE_HEADERS


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:6274",
        "http://127.0.0.1:5173",
        "https://claude.ai",
        "https://claude.com",
        "https://chatgpt.com",
    ],
)
def test_legitimate_browser_client_origins_are_accepted(origin: str) -> None:
    """Browser MCP clients send an Origin header and must not be blocked with 403."""
    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "browser-test", "version": "1.0"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Origin": origin,
            },
        )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"


def test_untrusted_origin_is_still_refused_with_403() -> None:
    """DNS rebinding origin protection stays active for unlisted origins."""
    with TestClient(build_app(_runner, allowed_hosts=[HOST])) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Accept": "application/json, text/event-stream",
                "Origin": "https://evil.example.com",
            },
        )
    assert response.status_code == 403


def _call_tool_over_http(
    app: Any,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(app) as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
            headers=headers,
        )
        assert init.status_code == 200
        call_headers = dict(headers)
        if session_id := init.headers.get("mcp-session-id"):
            call_headers["mcp-session-id"] = session_id
        call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            headers=call_headers,
        )
        assert call.status_code == 200
        return _extract_mcp_payload(call)["result"]


def test_unexpected_database_errors_are_sanitized_in_tool_responses() -> None:
    """Raw psycopg/connection/SQL internals must never reach HTTP tool callers."""

    def failing_db_runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        raise psycopg.OperationalError(
            "connection to server at 'db.secret-internal.supabase.co' failed: password rejected"
        )

    app = build_app(failing_db_runner, allowed_hosts=[HOST])
    result = _call_tool_over_http(app, "el_describe_warehouse", {})

    assert result["isError"] is True
    assert result["content"][0]["text"] == "Internal server error"
    assert "secret-internal" not in result["content"][0]["text"]


def test_query_timeout_returns_safe_actionable_message() -> None:
    def slow_runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        raise psycopg.errors.QueryCanceled(
            "canceling statement due to statement timeout; SELECT * FROM internal_secret_table"
        )

    app = build_app(slow_runner, allowed_hosts=[HOST])
    result = _call_tool_over_http(app, "el_describe_warehouse", {})

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "timed out" in text.lower()
    assert "internal_secret_table" not in text


def test_safe_validation_errors_remain_actionable_to_callers() -> None:
    def validation_runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        raise ValueError("limit must be 1 or more, got 0.")

    app = build_app(validation_runner, allowed_hosts=[HOST])
    result = _call_tool_over_http(app, "el_describe_warehouse", {})

    assert result["isError"] is True
    assert result["content"][0]["text"] == "limit must be 1 or more, got 0."


def test_app_lifespan_shutdown_closes_usage_store_pool() -> None:
    closed_connections: list[int] = []
    opened_connections = 0

    class FakeCursor:
        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def execute(self, statement: str, parameters: object) -> None:
            pass

        def fetchone(self) -> tuple[int, int]:
            return (50_000, 49_999)

    class FakeConnection:
        def __init__(self, conn_id: int) -> None:
            self.conn_id = conn_id

        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def close(self) -> None:
            closed_connections.append(self.conn_id)

    def make_connection() -> FakeConnection:
        nonlocal opened_connections
        opened_connections += 1
        return FakeConnection(opened_connections)

    def ok_runner(query: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "seasons": [],
            "data_coverage": {},
            "row_count": 1,
            "total_available": 1,
            "next_offset": None,
            "truncated": False,
        }

    store = PostgresUsageStore(make_connection)
    budget = DailyRowBudget(store)
    app = build_app(ok_runner, allowed_hosts=[HOST], row_budget=budget)

    # Lazy pool: nothing opened before a request runs.
    assert opened_connections == 0

    result = _call_tool_over_http(app, "el_describe_warehouse", {})
    assert result["isError"] is False
    # One connection served both reserve and settle, and was closed on lifespan exit.
    assert opened_connections == 1
    assert closed_connections == [1]
