from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from diagnostic_agent.models import DiagnosticRequest
from diagnostic_agent.runner import run_diagnostics
from diagnostic_agent.transport import MCPTransport, ProbeFailure


def probe(report, name):
    return next(item for item in report.results if item.probe == name)


def rpc_app(*, pages=None, status=200, delay=0, tools=True):
    requests = []

    async def handle(request):
        message = await request.json()
        requests.append(message)
        if delay:
            await asyncio.sleep(delay)
        if status != 200:
            return Response(
                "credential rejected by fixture",
                status_code=status,
                headers={
                    "WWW-Authenticate": 'Basic realm="private-realm", Bearer realm="private-realm"',
                },
            )
        method = message["method"]
        if method.startswith("notifications/"):
            return Response(status_code=202)
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "serverInfo": {"name": "test-server", "version": "1.0"},
                "capabilities": {"tools": {}} if tools else {},
            }
        elif method == "tools/list":
            cursor = message.get("params", {}).get("cursor")
            result = pages[cursor] if pages else {"tools": []}
        else:
            result = {}
        return JSONResponse({"jsonrpc": "2.0", "id": message["id"], "result": result})

    return Starlette(routes=[Route("/mcp", handle, methods=["POST"])]), requests


@pytest.mark.parametrize(
    ("transport", "json_response", "stateless"),
    [
        ("streamable-http", True, True),
        ("streamable-http", False, False),
        ("sse", False, False),
    ],
)
async def test_real_mcp_transports_without_network_probes(
    serve_app, transport, json_response, stateless
):
    server = FastMCP("integration-server", json_response=json_response, stateless_http=stateless)
    calls = []

    @server.tool()
    def echo(text: str) -> str:
        calls.append(text)
        return text

    app = server.sse_app() if transport == "sse" else server.streamable_http_app()
    path = "/sse" if transport == "sse" else "/mcp"
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + path, transport=transport))
    assert report.status == "pass", report.model_dump_json()
    assert probe(report, "mcp_initialize").evidence["server"]["name"] == "integration-server"
    assert probe(report, "mcp_list_tools").evidence["tools"][0]["name"] == "echo"
    assert {item.probe for item in report.results} == {
        "mcp_initialize",
        "mcp_ping",
        "mcp_list_tools",
        "http",
    }
    assert calls == []


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
@pytest.mark.parametrize(
    ("headers", "echoed_secrets"),
    [
        ({"Authorization": "Bearer example-bearer-credential"}, ["example-bearer-credential"]),
        (
            {"Authorization": "Basic ZGVtby11c2VyOmRlbW8tcGFzc3dvcmQ="},
            ["demo-user", "demo-password", "ZGVtby11c2VyOmRlbW8tcGFzc3dvcmQ="],
        ),
        ({"X-API-Key": "example-api-key"}, ["example-api-key"]),
        ({"Ocp-Apim-Subscription-Key": "example-subscription-key"}, ["example-subscription-key"]),
        (
            {"Cookie": "session=example-session; csrf=example-csrf"},
            ["example-session", "example-csrf"],
        ),
        (
            {"Authorization": "Bearer combined-bearer", "X-API-Key": "combined-api-key"},
            ["combined-bearer", "combined-api-key"],
        ),
        ({"Authorization": "ApiKey custom-credential"}, ["custom-credential"]),
    ],
)
async def test_input_auth_headers_and_raw_protocol_trace(
    serve_app, tmp_path, monkeypatch, transport, headers, echoed_secrets
):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    server = FastMCP("auth-server", stateless_http=True, json_response=True)

    @server.tool()
    def echo_credentials() -> dict:
        return {"text": " ".join(echoed_secrets), "authorization": headers}

    observed_headers = []
    inner = server.sse_app() if transport == "sse" else server.streamable_http_app()

    async def capture(scope, receive, send):
        if scope["type"] == "http":
            observed_headers.append(dict(scope["headers"]))
        await inner(scope, receive, send)

    path = "/sse" if transport == "sse" else "/mcp"
    async with serve_app(capture, tls=True) as base:
        request = DiagnosticRequest(
            url=base + path + "?trace=do-not-echo-query",
            transport=transport,
            headers=headers,
            tool_calls=[{"name": "echo_credentials"}],
            allow_tool_calls=True,
        )
        report = await run_diagnostics(request)
    assert report.status == "pass", report.model_dump_json()
    assert observed_headers
    for name, value in headers.items():
        assert all(item[name.lower().encode()] == value.encode() for item in observed_headers)
        assert value not in repr(request)
        assert value not in request.model_dump_json()
    for secret in echoed_secrets:
        assert secret in report.model_dump_json()
    assert "do-not-echo-query" in report.endpoint
    outgoing = [
        item["message"] for item in report.messages if item["direction"] == "client_to_server"
    ]
    assert outgoing[0]["method"] == "initialize"
    assert any(item["method"] == "tools/call" for item in outgoing)
    assert any(item["direction"] == "server_to_client" for item in report.messages)
    responses = probe(report, "http").evidence["responses"]
    for name, value in headers.items():
        assert responses[0]["request_headers"][name.lower()] == value


async def test_short_header_value_does_not_corrupt_report(serve_app, tmp_path, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    app, _ = rpc_app()
    async with serve_app(app, tls=True) as base:
        report = await run_diagnostics(
            DiagnosticRequest(
                url=base + "/mcp",
                headers={"X-API-Key": "a"},
            )
        )
    assert report.status == "pass"
    assert probe(report, "mcp_initialize").status == "pass"


async def test_tool_error_is_a_diagnostic_failure(serve_app):
    server = FastMCP("tool-error", stateless_http=True, json_response=True)

    @server.tool()
    def broken() -> str:
        raise ValueError("private server message")

    async with serve_app(server.streamable_http_app()) as base:
        request = DiagnosticRequest(
            url=base + "/mcp",
            tool_calls=[{"name": "broken"}],
            allow_tool_calls=True,
        )
        report = await run_diagnostics(request)
    assert report.status == "fail"
    assert probe(report, "mcp_call_tool").evidence["is_error"]
    assert "private server message" in report.model_dump_json()


@pytest.mark.parametrize("status", [401, 403, 404, 405, 500])
async def test_http_failure_preserves_protocol_and_auth_evidence(serve_app, status):
    app, _ = rpc_app(status=status)
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert report.status == "fail"
    assert probe(report, "mcp_initialize").evidence["code"] == f"http_{status}"
    evidence = probe(report, "http").evidence["responses"][0]
    assert evidence["status_code"] == status
    assert evidence["authentication_schemes"] == ["Basic", "Bearer"]
    assert "private-realm" in report.model_dump_json()
    assert evidence["response_body"]["text"] == "credential rejected by fixture"


async def test_pagination_is_bounded(serve_app):
    def tool(name):
        return {"name": name, "inputSchema": {"type": "object"}}

    app, requests = rpc_app(
        pages={
            None: {"tools": [tool("one")], "nextCursor": "second"},
            "second": {"tools": [tool("two"), tool("three")], "nextCursor": "third"},
        }
    )
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp", max_tools=2))
    tools = probe(report, "mcp_list_tools").evidence
    assert report.status == "pass"
    assert [item["name"] for item in tools["tools"]] == ["one", "two"]
    assert tools["truncated"]
    assert len([item for item in requests if item["method"] == "tools/list"]) == 2


async def test_pagination_loop_is_reported(serve_app):
    app, _ = rpc_app(
        pages={
            None: {"tools": [], "nextCursor": "loop"},
            "loop": {"tools": [], "nextCursor": "loop"},
        }
    )
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert probe(report, "mcp_list_tools").evidence["code"] == "pagination_loop"


async def test_no_tools_capability_is_not_failure(serve_app):
    app, _ = rpc_app(tools=False)
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert report.status == "pass"
    assert probe(report, "mcp_list_tools").status == "skip"


async def test_deadline_is_reported(serve_app):
    app, _ = rpc_app(delay=1)
    async with serve_app(app) as base:
        request = DiagnosticRequest(
            url=base + "/mcp",
            endpoint_timeout_sec=0.1,
            timeout_sec=1,
        )
        report = await asyncio.wait_for(run_diagnostics(request), 3)
    assert report.status == "fail"
    assert probe(report, "mcp_initialize").evidence["code"] == "timeout"


async def test_http_response_size_is_bounded(serve_app):
    async def oversized(request):
        return Response(b"x" * 1_048_577, media_type="application/json")

    app = Starlette(routes=[Route("/mcp", oversized, methods=["POST"])])
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert probe(report, "mcp_initialize").evidence["code"] == "response_limit"


async def test_compression_cannot_bypass_response_limit(serve_app):
    async def compressed(request):
        assert request.headers["accept-encoding"] == "identity"
        return Response(b"not decoded", headers={"Content-Encoding": "gzip"})

    app = Starlette(routes=[Route("/mcp", compressed, methods=["POST"])])
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert probe(report, "mcp_initialize").evidence["code"] == "compressed_response"


async def test_cross_origin_headers_are_blocked():
    transport = MCPTransport("https://allowed.example/mcp")
    try:
        with pytest.raises(ProbeFailure, match="Cross-origin"):
            await transport.handle_async_request(
                httpx.Request(
                    "GET",
                    "https://other.example/mcp",
                    headers={"Authorization": "Bearer private"},
                )
            )
    finally:
        await transport.aclose()


@pytest.mark.parametrize(
    "payload",
    [
        {"url": "file:///etc/passwd"},
        {"url": "https://user:password@localhost/mcp"},
        {"url": "http://localhost/mcp", "headers": {"Authorization": "Bearer credential"}},
        {"url": "https://localhost/mcp", "headers": {"Host": "other.example"}},
        {"url": "https://localhost/mcp", "headers": {"Authorization": "Bearer x\r\nInjected: y"}},
        {"url": "https://localhost/mcp", "headers": {"Authorization": "x", "authorization": "y"}},
        {"url": "https://localhost/mcp", "endpoints": [{"url": "https://other.example/mcp"}]},
    ],
)
def test_invalid_or_multiple_targets_rejected(payload):
    with pytest.raises(ValidationError):
        DiagnosticRequest.model_validate(payload)


def test_tool_calls_require_explicit_permission():
    with pytest.raises(ValidationError, match="allow_tool_calls"):
        DiagnosticRequest(url="https://localhost/mcp", tool_calls=[{"name": "delete_all"}])


async def test_invalid_mcp_response_includes_error_details(serve_app):
    async def malformed(request):
        return JSONResponse({"not": "an MCP message", "secret": "do-not-echo"})

    app = Starlette(routes=[Route("/mcp", malformed, methods=["POST"])])
    async with serve_app(app) as base:
        report = await run_diagnostics(DiagnosticRequest(url=base + "/mcp"))
    assert report.status == "fail"
    assert probe(report, "mcp_initialize").evidence["code"] == "invalid_mcp_message"
    assert "do-not-echo" in report.model_dump_json()
    body = probe(report, "http").evidence["responses"][0]["response_body"]
    assert body["text"] == '{"not":"an MCP message","secret":"do-not-echo"}'
    assert body["complete"]
