from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import Connection
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError, HttpResponseError
from pydantic import ValidationError
from starlette.responses import JSONResponse
from test_diagnostics import probe, rpc_app

from diagnostic_agent.connections import resolve_connection
from diagnostic_agent.models import DiagnosticRequest
from diagnostic_agent.runner import run_diagnostics
from diagnostic_agent.transport import ProbeFailure

PROJECT = "https://example-account.services.ai.azure.com/api/projects/example-project"
RESOURCE_ID = (
    "/subscriptions/example-sub/resourceGroups/example-rg/providers/Microsoft.CognitiveServices/"
    "accounts/example-account/projects/example-project/connections/my-mcp"
)


def connection(
    *, target="https://mcp.example.com/mcp", credentials=None, kind="RemoteTool_Preview"
):
    return Connection(
        {
            "name": "my-mcp",
            "id": RESOURCE_ID,
            "type": kind,
            "target": target,
            "isDefault": False,
            "credentials": credentials
            if credentials is not None
            else {
                "type": "CustomKeys",
                "Authorization": "Bearer stored-credential",
            },
            "metadata": {"owner": "diagnostics"},
        }
    )


@pytest.fixture
def foundry(monkeypatch):
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", PROJECT)
    credential = MagicMock()
    credential.__aenter__ = AsyncMock(return_value=credential)
    credential.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.connections.get = AsyncMock(return_value=connection())
    credential_factory = MagicMock(return_value=credential)
    client_factory = MagicMock(return_value=client)
    monkeypatch.setattr("diagnostic_agent.connections.DefaultAzureCredential", credential_factory)
    monkeypatch.setattr("diagnostic_agent.connections.AIProjectClient", client_factory)
    monkeypatch.setattr(
        "diagnostic_agent.runner.run_prompt_diagnostics", AsyncMock(return_value=[])
    )
    return SimpleNamespace(
        get=client.connections.get,
        client_factory=client_factory,
        credential=credential,
        client=client,
    )


@pytest.mark.parametrize("reference", ["my-mcp", RESOURCE_ID])
async def test_resolves_real_sdk_custom_keys_and_connection_target(foundry, reference):
    resolved, evidence = await resolve_connection(
        DiagnosticRequest(project_connection_id=reference)
    )
    assert resolved.url == "https://mcp.example.com/mcp"
    assert resolved.headers["authorization"].get_secret_value() == "Bearer stored-credential"
    assert foundry.get.await_args_list == [
        call(name="my-mcp", include_credentials=False),
        call(name="my-mcp", include_credentials=True),
    ]
    assert foundry.client_factory.call_args.kwargs["endpoint"] == PROJECT
    assert foundry.client_factory.call_args.kwargs["credential"] is foundry.credential
    foundry.credential.__aexit__.assert_awaited_once()
    foundry.client.__aexit__.assert_awaited_once()
    assert evidence["authentication_type"] == "CustomKeys"
    assert evidence["metadata"] == {"owner": "diagnostics"}


async def test_placeholder_target_and_inline_header_precedence(foundry):
    foundry.get.return_value = connection(
        target="_",
        credentials={
            "type": "CustomKeys",
            "Authorization": "Bearer old-credential",
            "Ocp-Apim-Subscription-Key": "stored-subscription",
        },
    )
    resolved, _ = await resolve_connection(
        DiagnosticRequest(
            project_connection_id="my-mcp",
            url="https://mcp.example.com/mcp",
            headers={"authorization": "Basic replacement", "X-Extra": "extra-value"},
        )
    )
    assert {name: value.get_secret_value() for name, value in resolved.headers.items()} == {
        "authorization": "Basic replacement",
        "ocp-apim-subscription-key": "stored-subscription",
        "x-extra": "extra-value",
    }


async def test_api_key_requires_explicit_header_name(foundry):
    foundry.get.return_value = connection(credentials={"type": "ApiKey", "key": "stored-api-key"})
    with pytest.raises(ProbeFailure, match="connection_key_header"):
        await resolve_connection(DiagnosticRequest(project_connection_id="my-mcp"))
    resolved, _ = await resolve_connection(
        DiagnosticRequest(
            project_connection_id="my-mcp",
            connection_key_header="X-API-Key",
        )
    )
    assert resolved.headers["x-api-key"].get_secret_value() == "stored-api-key"


async def test_no_auth_connection(foundry):
    foundry.get.return_value = connection(credentials={"type": "None"})
    resolved, _ = await resolve_connection(DiagnosticRequest(project_connection_id="my-mcp"))
    assert resolved.headers == {}
    foundry.get.assert_awaited_once_with(name="my-mcp", include_credentials=False)


@pytest.mark.parametrize("auth", ["AAD", "OAuth2", "AgenticIdentityToken_Preview"])
async def test_foundry_managed_auth_does_not_impersonate_agent_identity(foundry, auth):
    foundry.get.return_value = connection(credentials={"type": auth})
    report = await run_diagnostics(
        DiagnosticRequest(project_connection_id="my-mcp", test_prompt_agent=False)
    )
    assert report.status == "fail"
    assert probe(report, "foundry_connection").evidence["code"] == "connection_auth_unsupported"
    assert report.messages == []
    foundry.get.assert_awaited_once_with(name="my-mcp", include_credentials=False)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"target": "_"}, "connection_target_missing"),
        ({"credentials": {"type": "CustomKeys"}}, "connection_credentials_missing"),
        ({"kind": "CognitiveSearch"}, "connection_type_unsupported"),
    ],
)
async def test_invalid_stored_connection_is_reported(foundry, changes, code):
    foundry.get.return_value = connection(**changes)
    report = await run_diagnostics(
        DiagnosticRequest(project_connection_id="my-mcp", test_prompt_agent=False)
    )
    assert probe(report, "foundry_connection").evidence["code"] == code
    assert report.messages == []


async def test_credentials_cannot_be_forwarded_to_another_origin(foundry):
    report = await run_diagnostics(
        DiagnosticRequest(
            project_connection_id="my-mcp",
            url="https://other.example.com/mcp",
        )
    )
    assert probe(report, "foundry_connection").evidence["code"] == "connection_target_mismatch"
    assert report.messages == []


async def test_same_origin_path_override_is_allowed(foundry):
    foundry.get.return_value = connection(target="https://mcp.example.com")
    resolved, _ = await resolve_connection(
        DiagnosticRequest(
            project_connection_id="my-mcp",
            url="https://mcp.example.com/mcp?version=1",
        )
    )
    assert resolved.url.endswith("/mcp?version=1")


async def test_resource_id_must_match_configured_project(foundry):
    reference = RESOURCE_ID.replace("/projects/example-project/", "/projects/another-project/")
    report = await run_diagnostics(DiagnosticRequest(project_connection_id=reference))
    assert probe(report, "foundry_connection").evidence["code"] == "connection_project_mismatch"
    foundry.get.assert_not_awaited()


async def test_hosted_project_endpoint_takes_precedence(foundry, monkeypatch):
    hosted = "https://hosted-account.services.ai.azure.com/api/projects/hosted-project"
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", hosted)
    await resolve_connection(DiagnosticRequest(project_connection_id="my-mcp"))
    assert foundry.client_factory.call_args.kwargs["endpoint"] == hosted


async def test_missing_project_endpoint_is_actionable(foundry, monkeypatch):
    monkeypatch.delenv("AZURE_AI_PROJECT_ENDPOINT")
    report = await run_diagnostics(DiagnosticRequest(project_connection_id="my-mcp"))
    assert probe(report, "foundry_connection").evidence["code"] == "project_endpoint_missing"
    assert report.project_connection_id == "my-mcp"
    foundry.get.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_foundry_access_errors_are_reported(foundry, status):
    error = HttpResponseError(message=f"Foundry error {status}")
    error.status_code = status
    foundry.get.side_effect = error
    report = await run_diagnostics(DiagnosticRequest(project_connection_id="my-mcp"))
    evidence = probe(report, "foundry_connection").evidence
    assert evidence["code"] == f"connection_http_{status}"
    assert f"Foundry error {status}" in evidence["traceback"]
    foundry.credential.__aexit__.assert_awaited_once()


async def test_azure_identity_failure_has_actionable_diagnostic(foundry):
    foundry.get.side_effect = ClientAuthenticationError(message="No configured Azure identity")
    report = await run_diagnostics(DiagnosticRequest(project_connection_id="my-mcp"))
    evidence = probe(report, "foundry_connection").evidence
    assert evidence["code"] == "connection_identity_error"
    assert "az login" in evidence["hint"]
    assert "No configured Azure identity" in evidence["traceback"]


@pytest.mark.parametrize("secret_read", [False, True])
@pytest.mark.parametrize("status", [401, 403])
async def test_service_permission_denied_is_not_misclassified_as_identity_error(
    foundry, secret_read, status
):
    error = ClientAuthenticationError(message="PermissionDenied")
    error.status_code = status
    error.error = SimpleNamespace(code="PermissionDenied")
    foundry.get.side_effect = [connection(), error] if secret_read else error
    report = await run_diagnostics(DiagnosticRequest(project_connection_id="my-mcp"))
    evidence = probe(report, "foundry_connection").evidence
    assert evidence["code"] == f"connection_http_{status}"
    assert ("listSecrets/action" if secret_read else "connections/read") in evidence["hint"]
    assert len(foundry.get.await_args_list) == (2 if secret_read else 1)


async def test_connection_resolution_is_inside_deadline(foundry):
    async def blocked(**kwargs):
        await asyncio.sleep(10)

    foundry.get.side_effect = blocked
    report = await asyncio.wait_for(
        run_diagnostics(
            DiagnosticRequest(
                project_connection_id="my-mcp",
                endpoint_timeout_sec=0.1,
            )
        ),
        2,
    )
    assert probe(report, "foundry_connection").evidence["code"] == "timeout"


async def test_resolved_headers_are_revalidated(foundry):
    foundry.get.return_value = connection(
        credentials={
            "type": "CustomKeys",
            "Authorization": "Bearer invalid\r\nInjected: true",
        }
    )
    with pytest.raises(ValidationError):
        await resolve_connection(DiagnosticRequest(project_connection_id="my-mcp"))


async def test_connection_to_real_mcp_uses_stored_headers_and_full_trace(
    foundry, serve_app, tmp_path, monkeypatch
):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    inner, _ = rpc_app()
    seen = []

    async def capture(scope, receive, send):
        if scope["type"] == "http":
            seen.append(dict(scope["headers"]))
        await inner(scope, receive, send)

    async with serve_app(capture, tls=True) as base:
        foundry.get.return_value = connection(target=base + "/mcp?trace=connection-target")
        report = await run_diagnostics(DiagnosticRequest(project_connection_id=RESOURCE_ID))
    assert report.status == "pass", report.model_dump_json()
    assert report.results[0].probe == "foundry_connection"
    assert report.endpoint.endswith("?trace=connection-target")
    assert all(headers[b"authorization"] == b"Bearer stored-credential" for headers in seen)
    assert report.messages[0]["message"]["method"] == "initialize"
    assert "Bearer stored-credential" in report.model_dump_json()


async def test_real_projects_sdk_retrieves_connection_and_connects_to_mcp(
    serve_app, tmp_path, monkeypatch
):
    class Credential:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_token(self, *scopes, **kwargs):
            return AccessToken("local-project-test-token", int(time.time()) + 3600)

    inner, _ = rpc_app()
    project_requests = []

    async def dispatch(scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/api/projects/"):
            project_requests.append(scope)
            response = JSONResponse(connection(target=base + "/mcp").as_dict())
            await response(scope, receive, send)
        else:
            await inner(scope, receive, send)

    monkeypatch.setattr("diagnostic_agent.connections.DefaultAzureCredential", Credential)
    monkeypatch.setattr(
        "diagnostic_agent.connections.AIProjectClient",
        lambda **kwargs: AIProjectClient(**kwargs, connection_verify=str(tmp_path / "ca.pem")),
    )
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    async with serve_app(dispatch, tls=True) as base:
        monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", base + "/api/projects/local-project")
        report = await run_diagnostics(
            DiagnosticRequest(project_connection_id="my-mcp", test_prompt_agent=False)
        )
    assert report.status == "pass", report.model_dump_json()
    assert [request["method"] for request in project_requests] == ["GET", "POST"]
    for request in project_requests:
        assert dict(request["headers"])[b"authorization"] == b"Bearer local-project-test-token"
    assert "stored-credential" in report.model_dump_json()
