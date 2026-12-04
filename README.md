# Hosted MCP diagnostic agent

Test one remote MCP server from a Microsoft Foundry hosted agent. Supply its URL
and authentication headers, or reference a stored Foundry tool connection.
The agent checks MCP initialization, ping, and tool discovery, then returns the protocol trace.
It uses no LLM or model deployment.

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

Headers require an HTTPS URL. The agent does not acquire or refresh OAuth
tokens, perform interactive login, negotiate Digest/NTLM, or configure client
certificates. Supply an already-valid credential. A precomputed header alone
cannot implement a multi-step or per-request signing protocol.

MCP protocol headers, Host, and HTTP framing headers are managed by the client
and cannot be overridden. Header names are case-insensitive; duplicates are
rejected. Tokens for invoking Foundry and tokens for the MCP server are separate.

### Stored Foundry tool connections

**Prerequisite:** The identity reading the connection must have a role assignment
on the Foundry project that grants connection-read access. For hosted tests,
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

The agent uses `DefaultAzureCredential` to read connection metadata through the
Foundry Projects SDK. Only `CustomKeys` and `ApiKey` authentication trigger a
second `connections.get(..., include_credentials=True)` call. Anonymous
connections do not require secret-read permission. The agent then connects
**directly** to the MCP server. No connection is created or changed.

| Stored authentication | Behavior |
|---|---|
| `CustomKeys` | Private credential key names become HTTP header names; values are forwarded unchanged |
| `ApiKey` | Set `connection_key_header` to the required HTTP header name |
| `None` | Connect without stored authentication |
| Foundry-managed OAuth, Entra/managed identity, agentic identity, user delegation | Report unsupported; these require Foundry-managed execution rather than extracting static headers |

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
target's scheme, hostname, or port. Extra inline `headers` override stored
headers case-insensitively:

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

Connections are read on each invocation. This checks stored credentials and
direct MCP behavior, not Foundry's native tool broker, token delegation, or
connection caching. The Azure identity used to read the connection is **not**
substituted for the connection's MCP authentication.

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
OAuth configuration is correct.

#### Required role assignment

Before testing with `project_connection_id`, grant the identity used by
`DefaultAzureCredential` these Foundry data permissions:

| Connection authentication | Required data actions |
|---|---|
| All connections, including anonymous | `Microsoft.CognitiveServices/accounts/AIServices/connections/read` |
| `CustomKeys` or `ApiKey` | Also `Microsoft.CognitiveServices/accounts/AIServices/connections/listSecrets/action` |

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

Allow time for Azure RBAC propagation, then retry. Missing access is returned as
a `foundry_connection` diagnostic; Foundry can report `PermissionDenied` with
HTTP 401 as well as 403. Neither deployment nor the diagnostic agent grants
these permissions automatically.

Testing a direct `url` with optional inline `headers` does **not** require
Foundry connection-read permissions.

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

A valid invocation returns HTTP 200, even when an MCP check fails. Invalid input
returns HTTP 400. The report contains:

| Field | Contents |
|---|---|
| `endpoint`, `transport` | Full input URL, including its query string, and selected transport |
| `project_connection_id` | Connection reference, when supplied; retained even if resolution fails |
| `status` | `pass` or `fail` |
| `results` | Optional Foundry connection resolution, initialize, ping, tool discovery, optional calls, and HTTP evidence |
| `messages` | Raw MCP requests, notifications, responses, and stream errors, in observed order |
| `agent_session_id`, `invocation_id` | Foundry correlation IDs |
| `elapsed_ms` | Total diagnostic duration |

Each result has `probe`, `status`, `findings`, `elapsed_ms`, and `evidence`.
Initialize evidence includes protocol version, server identity, and
capabilities. Tool discovery includes tool definitions and schemas. HTTP
evidence includes full URLs, request/response headers, response bodies, status
codes, content types, and advertised authentication schemes. A body's
`complete=false` means its stream was stopped before EOF. Failures include
the error text and traceback.

**Reports are intentionally not redacted.** They can contain authentication
headers, MCP session IDs, URL query parameters, tool arguments, and tool output.
For stored connections, this includes the resolved credentials sent to MCP.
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

## Options and limits

| Field | Default | Limit / behavior |
|---|---|---|
| `timeout_sec` | `10` | 0.1-30 seconds per MCP operation |
| `endpoint_timeout_sec` | `60` | 0.1-180 seconds for the whole diagnostic |
| `max_pages` | `3` | 1-10 pages of tools |
| `max_tools` | `100` | 1-500 returned tool definitions |
| `allow_tool_calls` | `false` | Required for `tool_calls`; at most three calls |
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
azd deploy
```

No MCP credentials are stored in the deployment. Supply headers in each
invocation or reference a connection the hosted identity can read.
**Before using `project_connection_id`, complete the
[required role assignment](#required-role-assignment) for the hosted runtime
identity.** Deployment alone does not grant connection-read access.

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
