from __future__ import annotations

import asyncio
import codecs
import os
import ssl
from typing import Any

import httpx
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp.shared.message import SessionMessage
from pydantic import ValidationError


class ProbeFailure(Exception):
    def __init__(self, code: str, hint: str):
        self.code = code
        self.hint = hint
        super().__init__(hint)


def failure_details(exc: BaseException) -> dict[str, str]:
    if isinstance(exc, BaseExceptionGroup):
        leaves = [failure_details(item) for item in exc.exceptions]
        return next((leaf for leaf in leaves if leaf["code"] != "cancelled"), leaves[0])
    if isinstance(exc, ProbeFailure):
        return {"code": exc.code, "hint": exc.hint}
    if isinstance(exc, ValidationError):
        return {
            "code": "invalid_mcp_message",
            "hint": "The server returned a message that does not match the MCP JSON-RPC schema.",
        }
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return {"code": "timeout", "hint": "Check MCP server latency and timeout settings."}
    if isinstance(exc, asyncio.CancelledError):
        return {"code": "cancelled", "hint": "The operation was cancelled."}
    if isinstance(exc, httpx.ConnectError):
        return {
            "code": "connection_error",
            "hint": "The MCP connection failed. Use the network diagnostic agent for DNS/TCP/TLS.",
        }
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        hints = {
            401: "Check supplied authentication headers, credential expiry, and token audience.",
            403: "Check server authorization, subscription keys, and Origin policy.",
            404: "Check the MCP endpoint path and transport (usually /mcp or legacy /sse).",
            405: "Check the MCP transport and endpoint; a GET 405 alone can be valid.",
            406: "Check that the server supports application/json and text/event-stream.",
        }
        return {
            "code": f"http_{code}",
            "hint": hints.get(code, "Check the MCP server and its reverse proxy."),
        }
    return {
        "code": type(exc).__name__,
        "hint": "Check the protocol trace, HTTP evidence, and MCP server logs.",
    }


class LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, capture: dict[str, Any]):
        self.stream = stream
        self.capture = capture

    async def __aiter__(self):
        count = 0
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        async for chunk in self.stream:
            count += len(chunk)
            if count > 1_048_576:
                raise ProbeFailure(
                    "response_limit", "The server response exceeded the 1 MiB limit."
                )
            self.capture["text"] += decoder.decode(chunk)
            yield chunk
        self.capture["text"] += decoder.decode(b"", final=True)
        self.capture["complete"] = True

    async def aclose(self) -> None:
        await self.stream.aclose()


class MCPTransport(httpx.AsyncBaseTransport):
    """Bound responses and prevent caller headers from reaching another origin."""

    def __init__(self, url: str):
        self.origin = httpx.URL(url)
        context = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
        self.inner = httpx.AsyncHTTPTransport(verify=context, trust_env=False, retries=0)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if (request.url.scheme, request.url.host, request.url.port) != (
            self.origin.scheme,
            self.origin.host,
            self.origin.port,
        ):
            raise ProbeFailure(
                "cross_origin", "Cross-origin redirects and SSE endpoints are blocked."
            )
        response = await self.inner.handle_async_request(request)
        if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
            await response.aclose()
            raise ProbeFailure(
                "compressed_response",
                "Configure the MCP server to honor Accept-Encoding: identity. "
                "Compressed responses are rejected to enforce the response-size limit.",
            )
        capture = {"text": "", "complete": False}
        response.extensions["diagnostic_body"] = capture
        response.stream = LimitedStream(response.stream, capture)
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


class RecordingReceiveStream(ObjectReceiveStream):
    def __init__(self, stream, messages: list[dict[str, Any]]):
        self.stream = stream
        self.messages = messages

    async def receive(self):
        message = await self.stream.receive()
        if isinstance(message, SessionMessage):
            self.messages.append(
                {
                    "direction": "server_to_client",
                    "message": message.message.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                }
            )
        else:
            self.messages.append({"direction": "server_to_client", "error": str(message)})
        return message

    async def aclose(self) -> None:
        await self.stream.aclose()


class RecordingSendStream(ObjectSendStream):
    def __init__(self, stream, messages: list[dict[str, Any]]):
        self.stream = stream
        self.messages = messages

    async def send(self, message):
        self.messages.append(
            {
                "direction": "client_to_server",
                "message": message.message.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            }
        )
        await self.stream.send(message)

    async def aclose(self) -> None:
        await self.stream.aclose()
