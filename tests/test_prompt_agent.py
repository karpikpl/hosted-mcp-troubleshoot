from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from diagnostic_agent.models import DiagnosticRequest, ProbeResult, Report
from diagnostic_agent.prompt_agent import SERVER_LABEL, run_prompt_diagnostics
from diagnostic_agent.runner import run_diagnostics
from diagnostic_agent.transport import MCPTransport

PROJECT = "https://example.services.ai.azure.com/api/projects/test-project"
PROJECT_PATH = "/api/projects/test-project"
CALL = {"name": "search", "arguments": {"query": "diagnostic"}}


class FakeFoundry:
    def __init__(self):
        self.requests = []
        self.approvals = []
        self.auth_type = "None"
        self.proposal_override = {}
        self.response_status = 200
        self.terminal_status = "completed"
        self.omit_discovery = False
        self.cleanup_error = False
        self.block_responses = False
        self.lose_conversation = False
        self.lose_agent = False
        self.duplicate_approval = False
        self.require_consent = False
        self.cleanup_not_deleted = False
        self.response_started = asyncio.Event()

    async def handle(self, request):
        self.requests.append(request)
        assert request.url.path.startswith(PROJECT_PATH + "/")
        path = request.url.path.removeprefix(PROJECT_PATH)
        if request.method == "DELETE":
            status = 404 if self.lose_agent else 200
            if self.cleanup_error and "conversations" in path:
                status = 403
            deleted = status == 200 and not (self.cleanup_not_deleted and "conversations" in path)
            return httpx.Response(status, json={"deleted": deleted})
        if path == "/connections/my-mcp":
            return httpx.Response(
                200,
                json={
                    "id": "test-connection-id",
                    "name": "my-mcp",
                    "type": "RemoteTool",
                    "target": "https://mcp.example.com/mcp",
                    "credentials": {"type": self.auth_type},
                    "metadata": {"owner": "test"},
                },
            )
        body = json.loads(request.content)
        if path.startswith("/agents/") and path.endswith("/versions"):
            if self.lose_agent:
                raise httpx.ReadTimeout("Lost agent creation response", request=request)
            assert request.url.params["api-version"] == "v1"
            assert body["definition"]["kind"] == "prompt"
            assert body["definition"]["tools"][0]["require_approval"] == "always"
            assert body["definition"]["tools"][0]["project_connection_id"] == "my-mcp"
            return httpx.Response(
                201,
                json={"name": path.split("/")[2], "version": "1", **body},
            )
        if path == "/openai/v1/conversations":
            if self.lose_conversation:
                raise httpx.ReadTimeout("Lost conversation creation response", request=request)
            return httpx.Response(200, json={"id": "conv_test"})
        assert path == "/openai/v1/responses"
        assert body["conversation"] == "conv_test"
        assert body["agent_reference"]["name"].startswith("mcp-diag-probe-")
        self.response_started.set()
        if self.response_status != 200:
            return httpx.Response(
                self.response_status,
                json={
                    "error": {"code": "PermissionDenied", "message": "Native tool access denied"}
                },
            )
        output = []
        if not self.omit_discovery:
            output.append(
                {
                    "id": "mcpl_test",
                    "type": "mcp_list_tools",
                    "server_label": SERVER_LABEL,
                    "tools": [{"name": "search", "input_schema": {"type": "object"}}],
                }
            )
        if self.require_consent:
            output.append(
                {
                    "type": "oauth_consent_request",
                    "id": "consent_test",
                    "url": "https://login.example.com/consent",
                }
            )
        if isinstance(body["input"], list):
            self.approvals.extend(body["input"])
            if body["input"][0]["approve"]:
                output.append(
                    {
                        "type": "mcp_call",
                        "server_label": SERVER_LABEL,
                        "name": CALL["name"],
                        "arguments": json.dumps(CALL["arguments"]),
                        "output": json.dumps({"content": [{"type": "text", "text": "found"}]}),
                    }
                )
        elif body.get("tool_choice") == "required":
            output.append(
                {
                    "id": "approval_test",
                    "type": "mcp_approval_request",
                    "server_label": SERVER_LABEL,
                    "name": CALL["name"],
                    "arguments": json.dumps(CALL["arguments"]),
                    **self.proposal_override,
                }
            )
            if self.duplicate_approval:
                output.append({**output[-1], "id": "approval_duplicate"})
        terminal = {
            "id": "resp_test",
            "status": self.terminal_status,
            "output": output,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        data = (
            ": heartbeat\r\n\r\n"
            'data: {"type":"response.created","response":{"id":"resp_test"}}\r\n\r\n'
            + "data: "
            + json.dumps(
                {
                    "type": "response.completed"
                    if self.terminal_status == "completed"
                    else "response.failed",
                    "response": terminal,
                }
            )
            + "\r\n\r\ndata: [DONE]\r\n\r\n"
        ).encode()
        if self.block_responses:

            class Blocked(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b'data: {"type":"response.created","response":{"id":"resp_test"}}\n\n'
                    await asyncio.Event().wait()

            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Blocked()
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-request-id": "test-request",
                "set-cookie": "platform-session=platform-session-secret",
            },
            content=data,
        )


@pytest.fixture
def native(monkeypatch):
    foundry = FakeFoundry()
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", PROJECT)
    monkeypatch.setenv("FOUNDRY_DIAGNOSTIC_MODEL", "test-model")

    class Credential:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_token(self, scope):
            assert scope == "https://ai.azure.com/.default"
            return SimpleNamespace(token="runtime-azure-token")

    class Transport(MCPTransport):
        def __init__(self, url):
            self.origin = httpx.URL(url)

            async def handle(request):
                response = await foundry.handle(request)
                if response.is_stream_consumed:
                    return httpx.Response(
                        response.status_code,
                        headers=response.headers,
                        stream=httpx.ByteStream(response.content),
                    )
                return response

            self.inner = httpx.MockTransport(handle)

    monkeypatch.setattr("diagnostic_agent.prompt_agent.DefaultAzureCredential", Credential)
    monkeypatch.setattr("diagnostic_agent.prompt_agent.MCPTransport", Transport)
    return foundry


async def run_native(**kwargs):
    return await run_prompt_diagnostics(
        DiagnosticRequest(project_connection_id="my-mcp", **kwargs), budget_sec=5
    )


def evidence(results):
    return results[0].evidence


async def test_native_discovery_captures_actual_http_events_and_cleans_up(native):
    results = await run_native(prompt_agent_model="explicit-model")
    assert [item.status for item in results] == ["pass", "pass"]
    details = evidence(results)
    assert details["model"] == "explicit-model"
    assert details["responses"][0]["output"][0]["tools"][0]["name"] == "search"
    assert details["responses"][0]["usage"]["input_tokens"] == 10
    assert len(details["events"]) == 2
    assert all(item["response_body"]["complete"] for item in details["http"])
    assert details["http_scope"] == "diagnostic_agent_to_foundry"
    assert all(
        request.headers["traceparent"].split("-")[1] == details["trace_id"]
        for request in native.requests
    )
    assert all(
        request.headers["authorization"] == "Bearer runtime-azure-token"
        for request in native.requests
    )
    serialized = json.dumps([item.model_dump() for item in results])
    assert "runtime-azure-token" not in serialized
    assert "platform-session-secret" not in serialized
    assert "authorization" in details["http"][0]["omitted_credential_headers"]
    assert [request.method for request in native.requests][-2:] == ["DELETE", "DELETE"]
    assert native.approvals == []


async def test_native_connection_auth_is_delegated_without_reading_secrets(native):
    native.auth_type = "OAuth2"
    results = await run_native()
    assert results[0].status == "pass"
    assert evidence(results)["connection"]["credentials"]["type"] == "OAuth2"
    assert not any("getConnectionWithCredentials" in str(r.url) for r in native.requests)


async def test_completed_response_with_pending_oauth_consent_is_not_a_pass(native):
    native.auth_type = "OAuth2"
    native.require_consent = True
    results = await run_native()
    assert results[0].status == "fail"
    assert evidence(results)["code"] == "prompt_agent_consent_required"
    assert evidence(results)["consent_requests"][0]["id"] == "consent_test"
    assert results[1].status == "pass"


async def test_exact_explicit_tool_call_is_approved_and_executed(native):
    results = await run_native(allow_tool_calls=True, tool_calls=[CALL])
    assert results[0].status == "pass", evidence(results)
    assert native.approvals == [
        {"type": "mcp_approval_response", "approval_request_id": "approval_test", "approve": True}
    ]
    creation = next(r for r in native.requests if "/versions?" in str(r.url))
    tool = json.loads(creation.content)["definition"]["tools"][0]
    assert tool["allowed_tools"] == ["search"]
    assert len(evidence(results)["responses"]) == 2


@pytest.mark.parametrize(
    "override",
    [
        {"name": "delete_everything"},
        {"server_label": "unexpected"},
        {"arguments": '{"query":"different"}'},
        {"arguments": '{"query":"diagnostic","extra":null}'},
        {"arguments": "not-json"},
    ],
)
async def test_unexpected_tool_or_arguments_are_denied(native, override):
    native.proposal_override = override
    results = await run_native(allow_tool_calls=True, tool_calls=[CALL])
    assert results[0].status == "fail"
    assert evidence(results)["code"] == "prompt_agent_approval_mismatch"
    assert native.approvals[0]["approve"] is False
    assert results[1].status == "pass"


async def test_duplicate_requested_call_is_not_approved_twice(native):
    native.duplicate_approval = True
    results = await run_native(allow_tool_calls=True, tool_calls=[CALL])
    assert evidence(results)["code"] == "prompt_agent_approval_mismatch"
    assert [item["approve"] for item in native.approvals] == [True, False]


async def test_native_service_errors_preserve_body_and_still_delete_resources(native):
    native.response_status = 401
    results = await run_native()
    assert results[0].status == "fail"
    assert evidence(results)["code"] == "foundry_http_401"
    assert "Native tool access denied" in json.dumps(evidence(results)["http"])
    assert results[1].status == "pass"


async def test_model_text_without_native_mcp_discovery_is_not_a_pass(native):
    native.omit_discovery = True
    results = await run_native()
    assert evidence(results)["code"] == "prompt_agent_discovery_missing"


async def test_failed_response_is_not_a_successful_mcp_probe(native):
    native.terminal_status = "failed"
    results = await run_native()
    assert evidence(results)["code"] == "prompt_agent_response_failed"
    assert results[1].status == "pass"


async def test_cleanup_failure_is_reported_and_other_resource_is_still_deleted(native):
    native.cleanup_error = True
    results = await run_native()
    assert results[0].status == "pass"
    assert results[1].status == "fail"
    assert evidence(results)["cleanup"][-1] == {"resource": "agent", "status": "deleted"}


async def test_successful_http_cleanup_with_deleted_false_is_not_a_pass(native):
    native.cleanup_not_deleted = True
    results = await run_native()
    assert results[1].status == "fail"
    assert evidence(results)["cleanup"][-1] == {"resource": "agent", "status": "deleted"}


async def test_lost_conversation_id_reports_uncertain_cleanup(native):
    native.lose_conversation = True
    results = await run_native()
    assert results[0].status == "fail"
    assert results[1].status == "fail"
    assert evidence(results)["cleanup"][0]["status"] == "unknown"
    assert evidence(results)["cleanup"][-1]["status"] == "deleted"


async def test_lost_agent_creation_response_does_not_claim_confirmed_cleanup(native):
    native.lose_agent = True
    results = await run_native()
    assert results[0].status == "fail"
    assert results[1].status == "fail"
    assert evidence(results)["cleanup"][-1]["status"] == "unknown"


async def test_exhausted_diagnostic_budget_does_not_start_native_requests(native):
    results = await run_prompt_diagnostics(
        DiagnosticRequest(project_connection_id="my-mcp"), budget_sec=0
    )
    assert evidence(results)["code"] == "timeout"
    assert native.requests == []


async def test_timeout_during_native_stream_cleans_up(native):
    native.block_responses = True
    results = await asyncio.wait_for(
        run_prompt_diagnostics(DiagnosticRequest(project_connection_id="my-mcp"), budget_sec=0.1),
        2,
    )
    assert evidence(results)["code"] == "timeout"
    assert results[1].status == "pass"


async def test_cancellation_during_native_stream_cleans_up(native):
    native.block_responses = True
    task = asyncio.create_task(run_native())
    await asyncio.wait_for(native.response_started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [request.method for request in native.requests][-2:] == ["DELETE", "DELETE"]


async def test_missing_model_reports_required_configuration(native, monkeypatch):
    monkeypatch.delenv("FOUNDRY_DIAGNOSTIC_MODEL")
    results = await run_native()
    assert evidence(results)["code"] == "prompt_agent_model_missing"
    assert native.requests == []


@pytest.mark.parametrize("direct_only", [False, True])
async def test_connection_runs_native_automatically_unless_disabled(
    native, monkeypatch, direct_only
):
    direct = Report(
        endpoint="",
        transport="streamable-http",
        timestamp_utc="test",
        results=[
            ProbeResult(
                probe="foundry_connection",
                status="fail",
                findings=["Unsupported direct authentication"],
                evidence={"code": "connection_auth_unsupported"},
            )
        ],
    )
    monkeypatch.setattr(
        "diagnostic_agent.runner.run_direct_diagnostics", AsyncMock(return_value=direct)
    )
    report = await run_diagnostics(
        DiagnosticRequest(project_connection_id="my-mcp", test_prompt_agent=not direct_only)
    )
    assert report.status == ("fail" if direct_only else "pass")
    assert bool(native.requests) is not direct_only
    assert report.results[0].status == ("fail" if direct_only else "skip")
    assert report.endpoint == ("" if direct_only else "https://mcp.example.com/mcp")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": "https://example.com/mcp", "prompt_agent_model": "model"},
        {
            "project_connection_id": "my-mcp",
            "test_prompt_agent": False,
            "prompt_agent_model": "model",
        },
    ],
)
def test_native_model_requires_enabled_connection_probe(kwargs):
    with pytest.raises(ValidationError):
        DiagnosticRequest(**kwargs)
