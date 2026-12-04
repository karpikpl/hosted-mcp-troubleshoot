import asyncio
import json
import re

import httpx
import pytest
from starlette.requests import Request

from diagnostic_agent.models import DiagnosticRequest
from main import app, handle_invoke


def assert_formatted_usage(message):
    examples = re.findall(r"```json\n(.*?)\n```", message, re.DOTALL)
    assert len(examples) == 3
    for example in examples:
        DiagnosticRequest.model_validate_json(example)
    assert "[README](https://github.com/karpikpl/hosted-mcp-troubleshoot#readme)" in message


async def test_invocation_returns_report_and_correlation_ids(serve_app):
    from test_diagnostics import rpc_app

    server, _ = rpc_app()
    async with serve_app(server) as base:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent"
        ) as client:
            response = await client.post(
                "/invocations?agent_session_id=test-session",
                headers={"x-ms-invocation-id": "test-invocation"},
                json={"url": base + "/mcp"},
            )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pass"
    assert body["agent_session_id"] == "test-session"
    assert body["invocation_id"]


async def test_invocation_passes_inline_headers_without_echoing_them(monkeypatch):
    from diagnostic_agent.models import Report

    observed = {}

    async def capture(spec, **kwargs):
        observed.update({name: value.get_secret_value() for name, value in spec.headers.items()})
        return Report(endpoint=spec.url, transport=spec.transport, timestamp_utc="test")

    monkeypatch.setattr("main.run_diagnostics", capture)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post(
            "/invocations",
            json={"url": "https://example.com/mcp", "headers": {"X-API-Key": "private-key"}},
        )
    assert response.status_code == 200
    assert observed == {"X-API-Key": "private-key"}
    assert "private-key" not in response.text


async def test_validation_does_not_echo_input_secrets():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post(
            "/invocations",
            json={
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "super-private-password\r\ninvalid"},
            },
        )
    assert response.status_code == 400
    assert "super-private-password" not in response.text


@pytest.mark.parametrize(
    "content",
    [
        "hi",
        "",
        '{"url": "https://example.com", "headers": {"Authorization": "private-input"',
        '"private-input"',
        "[]",
        "https://invalid URL/private-input",
    ],
)
async def test_non_request_input_returns_help_without_running_diagnostics(monkeypatch, content):
    async def unexpected(*args, **kwargs):
        pytest.fail("Usage input must not run diagnostics or create a prompt agent")

    monkeypatch.setattr("main.run_diagnostics", unexpected)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post(
            "/invocations", content=content, headers={"Accept": "text/plain"}
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "project_connection_id" in response.text
    assert "https://learn.microsoft.com/api/mcp" in response.text
    assert_formatted_usage(response.text)
    assert "No diagnostics were run." in response.text
    assert "private-input" not in response.text


@pytest.mark.parametrize(
    "accept", [None, "application/json", "text/event-stream", "text/plain, text/event-stream"]
)
async def test_non_json_input_returns_playground_compatible_streaming_help(monkeypatch, accept):
    async def unexpected(*args, **kwargs):
        pytest.fail("Usage input must not run diagnostics or create a prompt agent")

    monkeypatch.setattr("main.run_diagnostics", unexpected)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post(
            "/invocations", content="hi", headers={"Accept": accept} if accept else None
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: report" in response.text
    payload = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    help_event = json.loads(payload)
    assert help_event["status"] == "help"
    assert "No diagnostics were run." in help_event["message"]
    assert help_event["delta"] == help_event["message"]
    assert_formatted_usage(help_event["delta"])


async def test_invalid_nested_diagnostic_object_still_returns_bad_request():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post(
            "/invocations",
            json={
                "url": "https://example.com/mcp",
                "allow_tool_calls": True,
                "tool_calls": [None],
            },
        )
    assert response.status_code == 400


async def test_plain_url_and_sse_report(serve_app):
    from test_diagnostics import rpc_app

    server, _ = rpc_app()
    async with serve_app(server) as base:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent"
        ) as client:
            response = await client.post(
                "/invocations",
                content=base + "/mcp",
                headers={"Accept": "text/event-stream"},
            )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert ": diagnostics started" in response.text
    assert "event: report" in response.text
    payload = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    assert json.loads(payload)["status"] == "pass"


async def test_oversized_body_rejected():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent"
    ) as client:
        response = await client.post("/invocations", content=b"x" * 65_537)
    assert response.status_code == 400


async def test_stream_disconnect_cancels_diagnostics(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def receive():
        return {
            "type": "http.request",
            "body": b'{"url":"https://localhost/mcp","stream":true}',
        }

    monkeypatch.setattr("main.run_diagnostics", blocked)
    request = Request({"type": "http", "headers": []}, receive)
    response = await handle_invoke(request)
    stream = response.body_iterator
    assert "started" in await anext(stream)
    await asyncio.wait_for(started.wait(), 1)
    await stream.aclose()
    assert cancelled.is_set()
