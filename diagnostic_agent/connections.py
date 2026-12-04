from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from azure.ai.projects.aio import AIProjectClient
from azure.core.exceptions import ClientAuthenticationError, HttpResponseError
from azure.identity.aio import DefaultAzureCredential

from diagnostic_agent.models import DiagnosticRequest
from diagnostic_agent.transport import ProbeFailure

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
RESOURCE_ID = re.compile(
    r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.CognitiveServices/"
    r"accounts/(?P<account>[^/]+)/projects/(?P<project>[^/]+)/connections/(?P<name>[^/]+)",
    re.IGNORECASE,
)
CONNECTION_TYPES = {"CustomKeys", "RemoteTool_Preview", "RemoteTool", "ApiKey"}


def connection_name(reference: str, project_endpoint: str) -> str:
    if NAME.fullmatch(reference):
        return reference
    match = RESOURCE_ID.fullmatch(reference)
    if not match or not NAME.fullmatch(match["name"]):
        raise ProbeFailure(
            "connection_reference",
            "Use a connection name or a full Cognitive Services project connection resource ID.",
        )
    endpoint = urlsplit(project_endpoint)
    if (endpoint.hostname or "").split(".")[0].lower() != match["account"].lower() or unquote(
        endpoint.path.rstrip("/").split("/")[-1]
    ).lower() != match["project"].lower():
        raise ProbeFailure(
            "connection_project_mismatch",
            "The resource ID belongs to another project. Configure the matching project endpoint.",
        )
    return match["name"]


def stored_headers(connection, key_header: str | None) -> dict[str, str]:
    credentials = connection.credentials
    if credentials is None:
        raise ProbeFailure(
            "connection_credentials_missing",
            "The connection returned no credentials. Check permission to read connection secrets.",
        )
    auth_type = getattr(credentials, "type", None)
    if auth_type == "None":
        return {}
    if auth_type == "CustomKeys":
        headers = credentials.credential_keys
        if not headers:
            raise ProbeFailure(
                "connection_credentials_missing",
                "The CustomKeys connection returned no stored headers. Check secret-read access.",
            )
        return dict(headers)
    if auth_type == "ApiKey":
        if not key_header:
            raise ProbeFailure(
                "connection_key_header_required",
                "Set connection_key_header (for example X-API-Key) for an ApiKey connection.",
            )
        if not credentials.api_key:
            raise ProbeFailure(
                "connection_credentials_missing", "The connection did not return its API key."
            )
        return {key_header: credentials.api_key}
    raise ProbeFailure(
        "connection_auth_unsupported",
        f"Connection authentication {auth_type!r} cannot be used as stored headers. "
        "Use CustomKeys/ApiKey/None. Foundry-managed OAuth, identity, and user delegation "
        "require a Foundry-managed execution path, not this direct MCP client.",
    )


def origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def configured_project_endpoint() -> str:
    project_endpoint = (
        (
            os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
            or os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
            or ""
        )
        .strip()
        .rstrip("/")
    )
    if not project_endpoint:
        raise ProbeFailure(
            "project_endpoint_missing",
            "Set FOUNDRY_PROJECT_ENDPOINT or AZURE_AI_PROJECT_ENDPOINT on the diagnostic agent.",
        )
    endpoint = urlsplit(project_endpoint)
    if (
        endpoint.scheme != "https"
        or not endpoint.hostname
        or endpoint.username
        or endpoint.password
        or endpoint.query
        or endpoint.fragment
        or not re.fullmatch(r"/api/projects/[^/]+", endpoint.path)
    ):
        raise ProbeFailure(
            "project_endpoint_invalid",
            "Use an HTTPS Foundry project endpoint ending in /api/projects/<project>.",
        )
    return project_endpoint


def connection_target(spec: DiagnosticRequest, connection) -> str:
    if connection.type not in CONNECTION_TYPES:
        raise ProbeFailure(
            "connection_type_unsupported",
            f"Connection type {connection.type!r} is not a stored MCP tool connection.",
        )
    target = connection.target if connection.target not in {"", "_", None} else None
    if target:
        DiagnosticRequest.validate_url(target)
    if spec.url and target and origin(spec.url) != origin(target):
        raise ProbeFailure(
            "connection_target_mismatch",
            "The supplied URL must have the same origin as the stored connection target.",
        )
    url = spec.url or target
    if not url:
        raise ProbeFailure(
            "connection_target_missing",
            "This connection has no target URL. Supply url alongside project_connection_id.",
        )
    return url


async def resolve_connection(spec: DiagnosticRequest) -> tuple[DiagnosticRequest, dict[str, Any]]:
    project_endpoint = configured_project_endpoint()
    name = connection_name(spec.project_connection_id or "", project_endpoint)
    requesting_secrets = False
    try:
        async with (
            DefaultAzureCredential() as credential,
            AIProjectClient(
                endpoint=project_endpoint,
                credential=credential,
                retry_total=0,
                connection_timeout=spec.timeout_sec,
                read_timeout=spec.timeout_sec,
            ) as client,
        ):
            connection = await client.connections.get(name=name, include_credentials=False)
            auth_type = getattr(connection.credentials, "type", None)
            if connection.type in CONNECTION_TYPES and auth_type in {"CustomKeys", "ApiKey"}:
                requesting_secrets = True
                connection = await client.connections.get(name=name, include_credentials=True)
    except HttpResponseError as exc:
        if isinstance(exc, ClientAuthenticationError) and exc.status_code is None:
            raise ProbeFailure(
                "connection_identity_error",
                "Azure authentication failed. Run az login locally, or configure the hosted "
                "agent identity and its Foundry connection permissions.",
            ) from exc
        permission_hint = (
            "The agent identity lacks connections/listSecrets/action permission."
            if requesting_secrets
            else "The agent identity lacks connections/read permission."
        )
        hints = {
            401: "Azure identity authentication to the Foundry project failed.",
            403: permission_hint,
            404: "Check the connection name/ID and the configured Foundry project.",
        }
        hint = hints.get(
            exc.status_code, "Foundry connection retrieval failed. Check the error details."
        )
        if getattr(exc.error, "code", None) == "PermissionDenied":
            hint = permission_hint
        raise ProbeFailure(
            f"connection_http_{exc.status_code}",
            hint,
        ) from exc

    url = connection_target(spec, connection)
    headers = {}
    for header, value in stored_headers(connection, spec.connection_key_header).items():
        if header.lower() in headers:
            raise ProbeFailure("connection_headers_invalid", "Stored header names are duplicated.")
        headers[header.lower()] = value
    headers.update({name.lower(): value for name, value in spec.headers.items()})
    resolved = DiagnosticRequest.model_validate(
        {
            **spec.model_dump(),
            "url": url,
            "headers": headers,
        }
    )
    return resolved, {
        "project_endpoint": project_endpoint,
        "name": connection.name,
        "id": connection.id,
        "type": connection.type,
        "authentication_type": connection.credentials.type,
        "target": connection.target,
        "metadata": connection.metadata,
        "effective_header_names": list(headers),
    }
