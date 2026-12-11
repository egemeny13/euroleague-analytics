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

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

import euroleague.mcp.http_app as http_app
from euroleague.mcp.http_app import (
    ANONYMOUS_SUBJECT,
    _call_record,
    auth_from_env,
    build_app,
    caller_subject,
    run_with_row_budget,
)
from euroleague.mcp.ratelimit import RequestCap
from euroleague.mcp.row_budget import DailyRowBudget, InMemoryUsageStore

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
