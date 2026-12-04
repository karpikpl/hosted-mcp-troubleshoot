# Hosted MCP diagnostic agent

Test one remote MCP server from a Microsoft Foundry hosted agent. Supply its URL
and authentication headers, or reference a stored Foundry tool connection.
The direct client checks MCP initialization, ping, and tool discovery without an
LLM. Connection-based requests also create a temporary prompt agent in the same
Foundry project to test Foundry's managed MCP path, then delete it. That test
requires an existing model deployment or route and incurs inference charges.

Based on the Invocations hosting pattern in Microsoft's
[diagnostic-agent sample](https://github.com/microsoft-foundry/foundry-samples/tree/main/samples/python/hosted-agents/bring-your-own/invocations/diagnostic-agent).
Use that agent for DNS, TCP, TLS, and other networking checks; this agent does
not run separate network probes.

## Input

```json
{
  "url": "https://my-server.example.com/mcp",
  "headers": {
    "Authorization": "Bearer <access-token>",
    "Ocp-Apim-Subscription-Key": "<subscription-key>"
  }
}
```

Provide `url` or `project_connection_id`. There is no server list or hostname
allowlist. With a direct URL, omit `headers` for anonymous access. For anonymous
checks, one plain-text HTTP(S) URL also works.

### Authentication schemes

The agent forwards the supplied headers without interpreting the authentication
scheme. Combine headers when a server requires more than one credential.

| Authentication | `headers` example |
|---|---|
| Anonymous | `{}` |
| OAuth / Entra bearer token | `{"Authorization": "Bearer <access-token>"}` |
| HTTP Basic | `{"Authorization": "Basic <base64(username:password)>"}` |
| API key | `{"X-API-Key": "<key>"}` |
| APIM subscription key | `{"Ocp-Apim-Subscription-Key": "<key>"}` |
| Cookie / session | `{"Cookie": "session=<session-value>"}` |
| Custom authorization scheme | `{"Authorization": "ApiKey <credential>"}` |

Headers require an HTTPS URL. The direct client does not acquire or refresh OAuth
tokens, perform interactive login, negotiate Digest/NTLM, or configure client
certificates. Supply an already-valid credential. A precomputed header alone
cannot implement a multi-step or per-request signing protocol.

MCP protocol headers, Host, and HTTP framing headers are managed by the client
and cannot be overridden. Header names are case-insensitive; duplicates are
rejected. Tokens for invoking Foundry and tokens for the MCP server are separate.

### Stored Foundry tool connections

**Prerequisites:** Configure a model for the automatic
[native prompt-agent test](#native-foundry-prompt-agent-test), or set
`test_prompt_agent=false` for direct-only testing. The identity reading the
connection must have a role assignment on the Foundry project that grants
connection-read access. For hosted tests,
this is the **hosted agent's runtime identity**, not the user invoking the agent.
This is required even when the MCP server itself is anonymous.
See [Required role assignment](#required-role-assignment).

Reference a connection in the diagnostic agent's configured Foundry project:

```json
{
  "project_connection_id": "my-mcp-connection"
}
```

The reference can be a connection name or a full ARM resource ID ending in
`/accounts/<account>/projects/<project>/connections/<name>`. Full IDs must match
the configured project's account and project.

The direct client uses `DefaultAzureCredential` to read connection metadata through
the Foundry Projects SDK. Only `CustomKeys` and `ApiKey` authentication trigger a
second `connections.get(..., include_credentials=True)` call. Anonymous
connections do not require secret-read permission. The agent then connects
**directly** to the MCP server. The native test references the same connection
from a temporary prompt agent. Neither test creates or changes a connection.

| Stored authentication | Direct client | Native prompt-agent test |
|---|---|---|
| `CustomKeys` | Private credential key names become HTTP header names; values are forwarded unchanged | Foundry uses the stored connection |
| `ApiKey` | Set `connection_key_header` to the required HTTP header name | Foundry uses the stored connection's configuration |
| `None` | Connect without stored authentication | Foundry connects without stored authentication |
| Foundry-managed OAuth, Entra/managed identity, agentic identity, user delegation | Skipped when the native test is enabled; unsupported in direct-only mode | Passed to Foundry's managed tool path; missing consent, delegation, or downstream permissions can still fail |

The supported connection categories are `CustomKeys`, `ApiKey`, and remote-tool
connections. Public connection metadata is reported, not forwarded as headers.
The agent does not infer a header name or add a `Bearer` prefix to an API key:

```json
{
  "project_connection_id": "my-api-key-connection",
  "connection_key_header": "X-API-Key"
}
```

If a CustomKeys connection has no target URL, or its target is `_`, also supply
`url`. A URL can override the stored path/query, but cannot change the stored
target's scheme, hostname, or port. For the direct client, extra inline `headers`
override stored headers case-insensitively:

```json
{
  "url": "https://my-server.example.com/mcp",
  "project_connection_id": "my-mcp-connection",
  "headers": {"X-Diagnostic-Request": "manual-test"}
}
```

Set `FOUNDRY_PROJECT_ENDPOINT` or `AZURE_AI_PROJECT_ENDPOINT` in the agent
environment to `https://<account>.services.ai.azure.com/api/projects/<project>`;
`FOUNDRY_PROJECT_ENDPOINT` takes precedence. The included `azure.yaml` passes
`AZURE_AI_PROJECT_ENDPOINT` to the hosted agent.

Connections are read on each invocation. The direct client checks stored
credentials and MCP behavior; the native test additionally exercises Foundry's
tool broker and its connection/authentication behavior. The direct client does
**not** substitute its Azure identity for the connection's MCP authentication.

#### Connection checks

The agent can diagnose:

- Invalid connection references, IDs pointing to another project, and missing
  connections, including misspelled names that return not found.
- Unsupported connection or authentication types, missing credentials or target
  URLs, malformed URLs, and invalid stored headers.
- HTTP authentication errors and MCP initialization, ping, discovery, or
  explicitly requested tool-call failures using the resolved connection.

It does not know the intended URL or header names. A syntactically valid typo,
such as the wrong endpoint path or API-key header name, may only appear as an
HTTP/MCP failure; inspect the returned metadata and raw trace to identify it.
Successful direct MCP checks do not prove that Foundry's managed tool broker or
OAuth configuration is correct; compare them with the native prompt-agent result.

#### Required role assignment

Before testing with `project_connection_id`, grant the identity used by
`DefaultAzureCredential` these Foundry data permissions:

| Connection authentication | Required data actions |
|---|---|
| All connections, including anonymous | `Microsoft.CognitiveServices/accounts/AIServices/connections/read` |
| `CustomKeys` or `ApiKey` | Also `Microsoft.CognitiveServices/accounts/AIServices/connections/listSecrets/action` |

The automatic native test also needs permission to create and delete prompt
agents and conversations, generate responses, and use the configured model.
The built-in **Foundry User** role grants the project-side permissions; a custom
role must include those operations as well. The model route and target MCP
service can have additional access or consent requirements.

For hosted tests, assign the role to the hosted runtime identity. For local
tests, run `az login` and ensure your signed-in identity has these permissions;
also export the project endpoint before starting the agent.

The built-in **Foundry User** role grants both permissions, but also grants
broader project data access. Assign it at the **project scope**, not the
subscription scope, or use an existing custom role for narrower access.
An existing assignment that already grants the required permissions is sufficient.

Run this as an operator allowed to create role assignments on the project.
Use the runtime identity's **principal/object ID**, not its client/application ID.
A `PermissionDenied` diagnostic includes the principal ID used for the request.

```bash
PROJECT_ID='/subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>'
AGENT_PRINCIPAL_ID='<hosted-runtime-principal-object-id>'

az role assignment create \
  --assignee-object-id "$AGENT_PRINCIPAL_ID" \
  --assignee-principal-type ServicePrincipal \
  --role 'Foundry User' \
  --scope "$PROJECT_ID"
```

Allow time for Azure RBAC propagation, then retry. Missing access is returned in
`foundry_connection` or `foundry_prompt_agent`; Foundry can report `PermissionDenied` with
HTTP 401 as well as 403. Neither deployment nor the diagnostic agent grants
these permissions automatically.

Testing a direct `url` with optional inline `headers` does **not** require
Foundry connection-read permissions or a model.

## Native Foundry prompt-agent test

When `project_connection_id` is supplied, the agent automatically runs both the
direct checks and a native prompt-agent test. Set `prompt_agent_model` in the
request, or configure `FOUNDRY_DIAGNOSTIC_MODEL` on the diagnostic agent:

```json
{
  "project_connection_id": "my-mcp-connection",
  "prompt_agent_model": "<existing-model-deployment-or-route>",
  "endpoint_timeout_sec": 180,
  "stream": true
}
```

The request-level model overrides the environment setting. No model is deployed
automatically. Missing model configuration produces a failed
`foundry_prompt_agent` result rather than silently skipping the test.
To keep a connection test model-free:

```json
{
  "project_connection_id": "my-mcp-connection",
  "test_prompt_agent": false
}
```

The native test creates a uniquely named `mcp-diag-probe-*` prompt agent in the
**same configured project**, attaches the existing connection by reference, and
creates a temporary conversation. It uses the connection's target unless a
same-origin URL override was supplied. Inline headers are passed as explicit
MCP-tool overrides. `connection_key_header` affects only the direct client;
the native test uses Foundry's stored authentication configuration.

Without explicit `tool_calls`, it requests discovery with `tool_choice=none`.
All native tools require approval. For explicit calls, it only approves an
exact server-label, tool-name, and JSON-arguments match, once per requested call.
Unexpected arguments, extra calls, and duplicate proposals are denied and
reported as failures. Model-written text alone is never treated as proof that
the connection works: a native MCP discovery item is required.

The `foundry_prompt_agent` result captures:

- Connection metadata, temporary resource IDs, model route, and the failing stage.
- Client-to-Foundry HTTP methods, URLs, request/response bodies and headers.
- Timestamped Responses events, MCP schemas, approval decisions, tool arguments,
  outputs, service errors, model usage, and final responses.
- A trace ID sent in `traceparent`, per-request `x-ms-client-request-id` values,
  and correlation headers returned by Foundry.

**Capture boundary:** Foundry's internal HTTP traffic from its tool broker to
the MCP server is not visible to this process. Native MCP events show what
Foundry reports, not the broker's raw wire requests or injected headers. Use
APIM or MCP server logs for those details; the recorded IDs can help correlate
requests where the service propagates them. The diagnostic runtime's Foundry
API authentication headers, session cookies, and identity-token acquisition
traffic are not exported. Direct MCP traces remain unredacted.

Cleanup runs after success, failure, timeout, or cancellation and deletes only
the temporary conversation and uniquely named diagnostic agent.
`foundry_prompt_cleanup` reports each deletion. Cleanup is best-effort and
shielded from cancellation, with up to five seconds per resource outside the
diagnostic deadline. Failed or uncertain cleanup includes the resource name/ID
for manual inspection; a lost creation response or process termination can
leave resources behind.

Native OAuth or user-delegation failures can include consent or authentication
errors. An `oauth_consent_request` is reported as
`prompt_agent_consent_required`, even when Foundry marks its response completed.
The consent items remain available in `consent_requests`.
The probe does not complete interactive consent, change the connection,
grant roles, or impersonate the user who invoked the diagnostic agent.

## Run locally

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen
uv run main.py
```

The local server listens on `127.0.0.1:8088`. Readiness is available at
`GET /readiness`.

Save an invocation body to a local, untracked `request.json`, then invoke:

```bash
curl -sS http://127.0.0.1:8088/invocations \
  -H 'Content-Type: application/json' \
  --data-binary @request.json
```

The default transport is Streamable HTTP. Set `"transport": "sse"` for legacy
HTTP+SSE servers. There is no automatic transport fallback.

## Output

A valid invocation returns HTTP 200, even when an MCP check fails. Greetings,
empty input, malformed JSON, non-object JSON, and invalid plain-URL input return
a usage message with HTTP 200 so the playground can display help instead of a
generic invocation error. No diagnostics, model calls, or temporary resources
are started for these inputs. Help defaults to an SSE `report` event with
`status: "help"`, `message`, and a matching `delta` text field. JSON-encoding the
text preserves Markdown paragraphs and code blocks in the Foundry playground,
which otherwise treats plain-text paragraph breaks as SSE event separators.
Send `Accept: text/plain` to receive the raw Markdown instead.

JSON diagnostic objects that fail schema validation, oversized requests, and
invalid UTF-8 still return HTTP 400. Diagnostic reports contain:

| Field | Contents |
|---|---|
| `endpoint`, `transport` | Resolved target URL, including its query string, and selected direct-client transport |
| `project_connection_id` | Connection reference, when supplied; retained even if resolution fails |
| `status` | `pass` or `fail` |
| `results` | Connection resolution, direct MCP checks and HTTP evidence, plus automatic native prompt-agent and cleanup results for connection requests |
| `messages` | Direct-client MCP requests, notifications, responses, and stream errors; native events are in the prompt-agent result |
| `agent_session_id`, `invocation_id` | Foundry correlation IDs |
| `elapsed_ms` | Total diagnostic duration |

Each result has `probe`, `status`, `findings`, `elapsed_ms`, and `evidence`.
Initialize evidence includes protocol version, server identity, and
capabilities. Tool discovery includes tool definitions and schemas. HTTP
evidence includes full URLs, request/response headers, response bodies, status
codes, content types, and advertised authentication schemes. A body's
`complete=false` means its stream was stopped before EOF. Failures include
the error text and traceback.

**Direct MCP reports are intentionally not redacted.** They can contain authentication
headers, MCP session IDs, URL query parameters, tool arguments, and tool output.
For stored connections, this includes the resolved credentials sent to MCP.
Native Foundry API capture omits only the runtime's platform credential headers
and session cookies; MCP overrides, tool arguments, output, and raw URLs are retained.
Handle request files, reports, and any collected logs as sensitive data. Limit
this agent to operators authorized to read those connection secrets. It can
connect to any caller-supplied target reachable from its runtime; it is not a public proxy.

SDK global telemetry setup is left off; the invocation response itself contains
the full diagnostic trace. Normal MCP/client logging is not suppressed.

## Optional tool calls

Tool calls are off by default. To execute a specific call:

```json
{
  "url": "https://my-server.example.com/mcp",
  "headers": {"Authorization": "Bearer <access-token>"},
  "allow_tool_calls": true,
  "tool_calls": [
    {"name": "get_service_status", "arguments": {}}
  ]
}
```

The agent executes only the explicitly named calls, in order, and includes
their results in the trace. Calls can change remote state, regardless of a
server's read-only annotation.
**With both connection tests enabled, each requested tool can execute twice:**
once directly and once through the prompt agent. Avoid mutating tools for
diagnostics; set `test_prompt_agent=false` to run only the direct test.

## Options and limits

| Field | Default | Limit / behavior |
|---|---|---|
| `timeout_sec` | `10` | 0.1-30 seconds per direct MCP operation and native HTTP connection/write timeout |
| `endpoint_timeout_sec` | `60` | 0.1-180 seconds shared by direct checks and the native test; cleanup can add up to 10 seconds |
| `max_pages` | `3` | 1-10 pages of tools |
| `max_tools` | `100` | 1-500 returned tool definitions |
| `allow_tool_calls` | `false` | Required for `tool_calls`; at most three calls |
| `test_prompt_agent` | `true` | Automatically test through a temporary prompt agent when a connection is supplied |
| `prompt_agent_model` | Environment setting | Existing model deployment/route; overrides `FOUNDRY_DIAGNOSTIC_MODEL` |
| `stream` | `false` | SSE heartbeats followed by one `event: report` |

Request bodies are limited to 64 KiB, headers to 20 entries with at most 8192
characters per value, and each response stream to 1 MiB. Discovery reports
`truncated=true` when a page/tool limit prevents complete discovery. There is no
additional truncation of individual message strings within the stream limit.

Use `"stream": true` or `Accept: text/event-stream` for longer checks. A client
disconnect cancels outstanding streamed work.

Cross-origin redirects and legacy SSE message endpoints are blocked so headers
are not forwarded to a different server. TLS verification remains enabled;
`SSL_CERT_FILE` can supply a private CA bundle. Proxy environment variables are
not used. Requests specify `Accept-Encoding: identity`; compressed responses
are rejected to keep the response-size limit effective.
Transport selection, pagination, and `max_tools` apply to the direct client.
Foundry manages its own MCP transport and discovery behavior. Native HTTP
responses, including Responses event streams, retain the same 1 MiB stream bound.

## Deploy to an existing Foundry project

Requires Azure Developer CLI with the `azure.ai.agents` extension and an existing
Foundry project with hosted agents enabled. This project does not provision
infrastructure. The included `azure.yaml` uses Python ZIP deployment.

```bash
azd auth login
azd env new mcp-diagnostics
azd env set AZURE_AI_PROJECT_ID '/subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>'
azd env set AZURE_AI_PROJECT_ENDPOINT 'https://<account>.services.ai.azure.com/api/projects/<project>'
azd env set AZURE_SUBSCRIPTION_ID '<subscription>'
azd env set AZURE_LOCATION '<region>'
azd env set FOUNDRY_DIAGNOSTIC_MODEL '<existing-model-deployment-or-route>'
azd deploy
```

For URL-only or direct-only tests, set `FOUNDRY_DIAGNOSTIC_MODEL` to an empty
string instead. The included `azure.yaml` passes this value into the hosted runtime.

No MCP credentials are stored in the deployment. Supply headers in each
invocation or reference a connection the hosted identity can read.
**Before using `project_connection_id`, complete the
[required role assignment](#required-role-assignment) for the hosted runtime
identity.** Deployment alone does not grant connection-read access or the
agent/conversation permissions required by the native test.

Invoke the deployed agent using Azure CLI authentication:

```bash
export FOUNDRY_PROJECT_ENDPOINT='https://<account>.services.ai.azure.com/api/projects/<project>'
TOKEN="$(az account get-access-token --resource https://ai.azure.com --query accessToken -o tsv)"
curl -sS -X POST \
  "$FOUNDRY_PROJECT_ENDPOINT/agents/mcp-diagnostic-agent/endpoint/protocols/invocations?api-version=v1" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @request.json
unset TOKEN
```

For container deployment, change the service to `language: docker`, remove
`codeConfiguration`, add `docker: {remoteBuild: false}`, and set
`AZURE_CONTAINER_REGISTRY_ENDPOINT` to your existing registry. Deploy with
`azd deploy`. The Dockerfile installs locked dependencies during the build,
not at runtime.

## Development

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```
