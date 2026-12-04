from __future__ import annotations

import asyncio
import json
import os

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from diagnostic_agent.models import DiagnosticRequest
from diagnostic_agent.runner import run_diagnostics

# The report captures protocol traffic without installing global HTTP instrumentation.
app = InvocationAgentServerHost(configure_observability=None, access_log=None)
MAX_BODY_BYTES = 65_536


async def parse_request(request: Request) -> DiagnosticRequest:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Request body exceeds 64 KiB.")
    text = body.decode("utf-8").strip()
    if text.startswith(("http://", "https://")):
        return DiagnosticRequest(url=text)
    return DiagnosticRequest.model_validate_json(text)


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
