from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
RESERVED_HEADERS = {
    "host",
    "content-length",
    "content-type",
    "accept",
    "accept-encoding",
    "connection",
    "transfer-encoding",
    "mcp-session-id",
    "mcp-protocol-version",
    "proxy-authorization",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ToolCall(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)


class DiagnosticRequest(StrictModel):
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    project_connection_id: str | None = Field(default=None, min_length=1, max_length=2048)
    connection_key_header: str | None = Field(default=None, min_length=1, max_length=128)
    transport: Literal["streamable-http", "sse"] = "streamable-http"
    headers: dict[str, SecretStr] = Field(default_factory=dict, max_length=20, repr=False)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=3)
    timeout_sec: float = Field(default=10, ge=0.1, le=30, allow_inf_nan=False)
    endpoint_timeout_sec: float = Field(default=60, ge=0.1, le=180, allow_inf_nan=False)
    max_pages: int = Field(default=3, ge=1, le=10)
    max_tools: int = Field(default=100, ge=1, le=500)
    allow_tool_calls: bool = False
    test_prompt_agent: bool = True
    prompt_agent_model: str | None = Field(default=None, min_length=1, max_length=512)
    stream: bool = False

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parts = urlsplit(value)
            port = parts.port
            valid = (
                parts.scheme in {"http", "https"}
                and parts.hostname
                and not parts.username
                and not parts.password
                and not parts.fragment
                and not any(ord(char) < 33 or ord(char) > 126 for char in value)
                and "\\" not in value
                and (port is None or 1 <= port <= 65535)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "Use an http(s) URL without user info, fragments, or control characters."
            )
        return value

    @model_validator(mode="after")
    def validate_auth(self) -> DiagnosticRequest:
        if not self.url and not self.project_connection_id:
            raise ValueError("Provide url or project_connection_id.")
        if self.prompt_agent_model and (
            not self.project_connection_id or not self.test_prompt_agent
        ):
            raise ValueError("prompt_agent_model requires a connection and test_prompt_agent=true.")
        if self.connection_key_header:
            if not self.project_connection_id:
                raise ValueError("connection_key_header requires project_connection_id.")
            if (
                not HEADER_NAME.fullmatch(self.connection_key_header)
                or self.connection_key_header.lower() in RESERVED_HEADERS
            ):
                raise ValueError("Invalid or reserved connection_key_header.")
        seen = set()
        for header, secret in self.headers.items():
            if not HEADER_NAME.fullmatch(header) or header.lower() in RESERVED_HEADERS:
                raise ValueError("Invalid or reserved header name.")
            if header.lower() in seen:
                raise ValueError("Header names must be unique, ignoring case.")
            seen.add(header.lower())
            value = secret.get_secret_value()
            if len(value) > 8192 or any(ord(char) < 32 or ord(char) > 126 for char in value):
                raise ValueError("Header values must be printable ASCII, at most 8192 characters.")
        if self.headers and self.url and urlsplit(self.url).scheme != "https":
            raise ValueError("Caller-supplied headers require HTTPS.")
        if self.tool_calls and not self.allow_tool_calls:
            raise ValueError(
                "Set allow_tool_calls=true to execute the explicitly listed tool calls."
            )
        return self


class ProbeResult(BaseModel):
    probe: str
    status: Literal["pass", "fail", "skip"]
    findings: list[str]
    elapsed_ms: float = 0
    evidence: dict[str, Any] = Field(default_factory=dict)


class Report(BaseModel):
    schema_version: str = "2.0"
    endpoint: str
    transport: str
    project_connection_id: str | None = None
    status: Literal["pass", "fail"] = "pass"
    timestamp_utc: str
    agent_session_id: str | None = None
    invocation_id: str | None = None
    elapsed_ms: float = 0
    results: list[ProbeResult] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
