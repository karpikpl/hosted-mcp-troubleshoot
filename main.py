from __future__ import annotations

import asyncio
import json
import os

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from diagnostic_agent.models import DiagnosticRequest
from diagnostic_agent.runner import run_diagnostics

# The report captures protocol traffic without installing global HTTP instrumentation.
app = InvocationAgentServerHost(configure_observability=None, access_log=None)
MAX_BODY_BYTES = 65_536
USAGE_MESSAGE = """## MCP diagnostics

Send a JSON diagnostic request, or paste one MCP server URL.

### Public MCP server

```json
{
  "url": "https://learn.microsoft.com/api/mcp"
}
```

### Foundry tool connection

```json
{
  "project_connection_id": "your-connection-name"
}
```

### Authentication headers

```json
{
  "url": "https://your-server.example.com/mcp",
  "headers": {
    "Authorization": "Bearer YOUR_ACCESS_TOKEN"
  }
}
```

- Authentication headers require HTTPS.
- Connection tests use the configured model.
  Set `test_prompt_agent` to `false` for direct-only checks.
- No diagnostics were run.

See the [README](https://github.com/karpikpl/hosted-mcp-troubleshoot#readme)
for setup, authentication options, and more examples.
"""


async def parse_request(request: Request) -> DiagnosticRequest | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Request body exceeds 64 KiB.")
    text = body.decode("utf-8").strip()
    plain_url = text.startswith(("http://", "https://"))
    try:
        if plain_url:
            return DiagnosticRequest(url=text)
        return DiagnosticRequest.model_validate_json(text)
    except ValidationError as exc:
        if plain_url or any(
            not error["loc"] and error["type"] in {"json_invalid", "model_type"}
            for error in exc.errors(include_input=False, include_context=False)
        ):
            return None
        raise


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    try:
        spec = await parse_request(request)
    except ValidationError as exc:
        return JSONResponse(
            {
                "status": "invalid_request",
                "errors": [
                    {"location": list(error["loc"]), "type": error["type"]}
                    for error in exc.errors(include_input=False, include_context=False)
                ],
                "hint": "Provide url or project_connection_id and optional headers (HTTPS only); "
                "tool calls also require allow_tool_calls=true. See README.md for the schema.",
            },
            status_code=400,
        )
    except (ValueError, UnicodeError):
        return JSONResponse(
            {
                "status": "invalid_request",
                "hint": "Send a JSON request or one plain-text http(s) URL, at most 64 KiB.",
            },
            status_code=400,
        )

    if spec is None:
        accept = request.headers.get("accept", "")
        if "text/plain" in accept and "text/event-stream" not in accept:
            return PlainTextResponse(USAGE_MESSAGE)

        async def help_event():
            # JSON-encoded deltas preserve paragraph breaks in the playground's SSE parser.
            payload = json.dumps(
                {"status": "help", "message": USAGE_MESSAGE, "delta": USAGE_MESSAGE}
            )
            yield f"event: report\ndata: {payload}\n\n"

        return StreamingResponse(
            help_event(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def build():
        return (
            await run_diagnostics(
                spec,
                session_id=getattr(request.state, "session_id", None),
                invocation_id=getattr(request.state, "invocation_id", None),
            )
        ).model_dump(mode="json")

    if spec.stream or "text/event-stream" in request.headers.get("accept", ""):

        async def events():
            task = asyncio.create_task(build())
            try:
                yield ": diagnostics started\n\n"
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=5)
                    if not done:
                        yield ": diagnostic heartbeat\n\n"
                yield f"event: report\ndata: {json.dumps(task.result())}\n\n"
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(await build())


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"))
