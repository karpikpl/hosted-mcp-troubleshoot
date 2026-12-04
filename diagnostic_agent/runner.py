from __future__ import annotations

import re
import time
import traceback
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.request import parse_http_list

import anyio
import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from diagnostic_agent.connections import resolve_connection
from diagnostic_agent.models import DiagnosticRequest, ProbeResult, Report
from diagnostic_agent.prompt_agent import run_prompt_diagnostics
from diagnostic_agent.transport import (
    MCPTransport,
    ProbeFailure,
    RecordingReceiveStream,
    RecordingSendStream,
    failure_details,
)


@asynccontextmanager
async def open_transport(spec: DiagnosticRequest, client: httpx.AsyncClient):
    if spec.transport == "streamable-http":
        async with streamable_http_client(spec.url, http_client=client) as (read, write, _):
            yield read, write
    else:

        @asynccontextmanager
        async def borrow_client(**_kwargs):
            yield client

        async with sse_client(spec.url, httpx_client_factory=borrow_client) as streams:
            yield streams


async def run_diagnostics(
    spec: DiagnosticRequest, *, session_id: str | None = None, invocation_id: str | None = None
) -> Report:
    started = time.perf_counter()
    report = await run_direct_diagnostics(spec, session_id=session_id, invocation_id=invocation_id)
    if spec.project_connection_id and spec.test_prompt_agent:
        for item in report.results:
            if item.evidence.get("code") == "connection_auth_unsupported":
                item.status = "skip"
                item.findings = ["Direct stored-header testing cannot exercise this auth type."]
        native_results = await run_prompt_diagnostics(
            spec, budget_sec=spec.endpoint_timeout_sec - (time.perf_counter() - started)
        )
        if not report.endpoint and native_results:
            report.endpoint = native_results[0].evidence.get("effective_url", "")
        report.results.extend(native_results)
    report.status = "fail" if any(item.status == "fail" for item in report.results) else "pass"
    report.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return report


async def run_direct_diagnostics(
    spec: DiagnosticRequest, *, session_id: str | None = None, invocation_id: str | None = None
) -> Report:
    started = time.perf_counter()
    report = Report(
        endpoint=spec.url or "",
        transport=spec.transport,
        project_connection_id=spec.project_connection_id,
        timestamp_utc=datetime.now(UTC).isoformat(),
        agent_session_id=session_id,
        invocation_id=invocation_id,
    )
    stage = "foundry_connection" if spec.project_connection_id else "mcp_initialize"
    stage_started = time.perf_counter()
    events: list[dict[str, Any]] = []
    incoming_error: Exception | None = None

    async def on_message(message) -> None:
        nonlocal incoming_error
        if isinstance(message, Exception):
            incoming_error = message
            raise ProbeFailure("mcp_stream_error", "MCP input processing stopped.")

    def start(name: str) -> None:
        nonlocal stage, stage_started
        stage, stage_started = name, time.perf_counter()

    def result(status: str, finding: str, evidence: dict[str, Any] | None = None) -> None:
        report.results.append(
            ProbeResult(
                probe=stage,
                status=status,
                findings=[finding],
                elapsed_ms=round((time.perf_counter() - stage_started) * 1000, 1),
                evidence=evidence or {},
            )
        )

    async def operation(name: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        start(name)
        with anyio.fail_after(spec.timeout_sec):
            return await fn()

    async def observe(response: httpx.Response) -> None:
        if len(events) < 60:
            schemes = []
            for challenge in response.headers.get_list("www-authenticate"):
                for part in parse_http_list(challenge):
                    scheme = part.split(" ", 1)[0]
                    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", scheme):
                        schemes.append(scheme)
            events.append(
                {
                    "method": response.request.method,
                    "url": str(response.request.url),
                    "request_headers": dict(response.request.headers),
                    "response_headers": dict(response.headers),
                    "response_body": response.extensions["diagnostic_body"],
                    "status_code": response.status_code,
                    "content_type": response.headers.get("content-type", "").split(";")[0],
                    "authentication_required": response.status_code == 401,
                    "authentication_schemes": list(dict.fromkeys(schemes)),
                    "session_header_present": "mcp-session-id" in response.headers,
                }
            )
            if response.status_code >= 400:
                await response.aread()

    try:
        with anyio.fail_after(spec.endpoint_timeout_sec):
            if spec.project_connection_id:
                spec, evidence = await operation(
                    "foundry_connection", lambda: resolve_connection(spec)
                )
                report.endpoint = spec.url
                result("pass", "Foundry connection target and stored headers resolved.", evidence)
            headers = {name: value.get_secret_value() for name, value in spec.headers.items()}
            start("mcp_initialize")
            async with httpx.AsyncClient(
                transport=MCPTransport(spec.url),
                headers={"Accept-Encoding": "identity", **headers},
                timeout=httpx.Timeout(spec.timeout_sec),
                follow_redirects=False,
                trust_env=False,
                event_hooks={"response": [observe]},
            ) as client:
                async with open_transport(spec, client) as (read, write):
                    async with ClientSession(
                        RecordingReceiveStream(read, report.messages),
                        RecordingSendStream(write, report.messages),
                        read_timeout_seconds=timedelta(seconds=spec.timeout_sec),
                        message_handler=on_message,
                    ) as session:
                        init = await operation("mcp_initialize", session.initialize)
                        result(
                            "pass",
                            "MCP initialization and initialized notification completed.",
                            {
                                "protocol_version": init.protocolVersion,
                                "server": init.serverInfo.model_dump(exclude_none=True),
                                "capabilities": init.capabilities.model_dump(exclude_none=True),
                            },
                        )
                        await operation("mcp_ping", session.send_ping)
                        result("pass", "MCP ping succeeded.")

                        if init.capabilities.tools is not None:
                            cursor = None
                            seen_cursors: set[str] = set()
                            tools: list[dict[str, Any]] = []
                            truncated = False
                            for _ in range(spec.max_pages):
                                page = await operation(
                                    "mcp_list_tools",
                                    lambda cursor=cursor: session.list_tools(cursor=cursor),
                                )
                                remaining = spec.max_tools - len(tools)
                                tools.extend(
                                    tool.model_dump(exclude_none=True)
                                    for tool in page.tools[:remaining]
                                )
                                truncated = len(page.tools) > remaining
                                cursor = page.nextCursor
                                if not cursor or len(tools) >= spec.max_tools:
                                    break
                                if cursor in seen_cursors:
                                    raise ProbeFailure(
                                        "pagination_loop",
                                        "The MCP server repeated a tools/list pagination cursor.",
                                    )
                                seen_cursors.add(cursor)
                            result(
                                "pass",
                                "MCP tools/list succeeded.",
                                {
                                    "tools": tools,
                                    "count": len(tools),
                                    "truncated": truncated or bool(cursor),
                                },
                            )
                        else:
                            start("mcp_list_tools")
                            result("skip", "The server does not advertise the tools capability.")

                        for call in spec.tool_calls:
                            if init.capabilities.tools is None:
                                start("mcp_call_tool")
                                raise ProbeFailure(
                                    "tools_not_supported",
                                    "The server does not advertise tool support.",
                                )
                            response = await operation(
                                "mcp_call_tool",
                                lambda call=call: session.call_tool(
                                    call.name, arguments=call.arguments
                                ),
                            )
                            evidence: dict[str, Any] = {
                                "tool": call.name,
                                "is_error": bool(response.isError),
                                "content_types": [item.type for item in response.content],
                            }
                            evidence["output"] = response.model_dump(mode="json", exclude_none=True)
                            result(
                                "fail" if response.isError else "pass",
                                "The explicitly requested tool call returned an error."
                                if response.isError
                                else "The explicitly requested tool call succeeded.",
                                evidence,
                            )
                        start("mcp_session_close")
    except Exception as exc:
        details = failure_details(incoming_error or exc)
        failed_post = next(
            (
                event
                for event in reversed(events)
                if event["method"] == "POST" and event["status_code"] >= 400
            ),
            None,
        )
        if failed_post and not details["code"].startswith("http_"):
            # Some SDK errors (notably initial HTTP 404) become generic MCP session errors.
            request = httpx.Request("POST", spec.url)
            details = failure_details(
                httpx.HTTPStatusError(
                    "",
                    request=request,
                    response=httpx.Response(failed_post["status_code"], request=request),
                )
            )
        details.update(
            {
                "error": str(incoming_error or exc),
                "traceback": "".join(traceback.format_exception(incoming_error or exc)),
            }
        )
        result("fail", "The diagnostic stage failed.", details)
    if events:
        start("http")
        # A 405 on the optional GET stream or session DELETE is not an MCP handshake failure.
        bad = any(
            event["status_code"] >= 400
            and not (event["method"] in {"GET", "DELETE"} and event["status_code"] == 405)
            for event in events
        )
        result(
            "fail" if bad else "pass",
            "HTTP response metadata from MCP traffic.",
            {"responses": events},
        )
    report.status = "fail" if any(item.status == "fail" for item in report.results) else "pass"
    report.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return report
