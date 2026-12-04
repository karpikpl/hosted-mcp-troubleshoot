import asyncio
import json

import httpx
from starlette.requests import Request

from main import app, handle_invoke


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
