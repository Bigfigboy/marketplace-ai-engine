"""Schemas of the third-party agent registry API (``/registry/external-agents``)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ApprovalStatus = Literal["pending", "approved", "rejected"]
EffectiveStatus = Literal["pending", "approved", "rejected", "disabled"]
AuthMethod = Literal["hmac_sha256", "bearer"]
Visibility = Literal["marketplace", "restricted"]
LanguageCode = Literal["ru", "kk", "en"]
SLUG_PATTERN = r"^[a-z][a-z0-9-]{1,63}$"
MAX_SCHEMA_BYTES = 32 * 1024


def _small_json(value: dict[str, Any], name: str) -> dict[str, Any]:
    if len(json.dumps(value, ensure_ascii=False)) > MAX_SCHEMA_BYTES:
        raise ValueError(f"{name} is larger than {MAX_SCHEMA_BYTES} bytes")
    return value


class _AgentFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=4000)
    category: str = Field(default="other", min_length=1, max_length=64)
    version: str = Field(default="1.0.0", pattern=r"^[0-9A-Za-z.+-]{1,32}$")
    developer_id: str = Field(min_length=1, max_length=128, description="Developer profile id in Backend 2")
    backend_ref: str | None = Field(default=None, max_length=128,
                                    description="Backend 2 reference, e.g. agent_submissions.id")
    api_version: Literal["1"] = "1"
    endpoint_url: str = Field(min_length=12, max_length=2048, description="Public HTTPS URL of the agent's run endpoint")
    health_url: str | None = Field(default=None, max_length=2048, description="Optional HTTPS health URL, same origin")
    auth_method: AuthMethod = "hmac_sha256"
    auth_secret: str | None = Field(default=None, min_length=16, max_length=512, repr=False,
                                    description="Write-only. Bearer token of the agent, or an HMAC secret. "
                                                "For hmac_sha256 it is generated if omitted.")
    approval_status: ApprovalStatus = "pending"
    is_active: bool = True
    visibility: Visibility = "marketplace"
    supported_languages: list[LanguageCode] = Field(default_factory=lambda: ["ru", "kk", "en"], min_length=1)
    capabilities: list[str] = Field(default_factory=list, max_length=20)
    input_schema: dict[str, Any] = Field(default_factory=dict, description="JSON Schema of run options")
    output_schema: dict[str, Any] = Field(default_factory=dict, description="JSON Schema of the agent's `data`")
    accepts_history: bool = False
    timeout_seconds: float = Field(default=30.0, ge=1, le=120)
    max_concurrency: int = Field(default=4, ge=1, le=50)

    @field_validator("capabilities")
    @classmethod
    def _caps(cls, value: list[str]) -> list[str]:
        for item in value:
            if not (1 <= len(item) <= 64):
                raise ValueError("capability names must be 1-64 characters")
        return value

    @field_validator("supported_languages")
    @classmethod
    def _langs(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    @field_validator("input_schema")
    @classmethod
    def _input(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _small_json(value, "input_schema")

    @field_validator("output_schema")
    @classmethod
    def _output(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _small_json(value, "output_schema")


class ExternalAgentUpsert(_AgentFields):
    """Full configuration (``PUT``): creates the agent or replaces its configuration."""

    expected_revision: int | None = Field(default=None, ge=1,
                                          description="Optimistic concurrency: fail with 409 if the stored revision differs")


class ExternalAgentPatch(BaseModel):
    """Partial update (``PATCH``). Changing ``endpoint_url`` resets approval to ``pending``
    unless ``approval_status`` is sent in the same request."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    version: str | None = Field(default=None, pattern=r"^[0-9A-Za-z.+-]{1,32}$")
    backend_ref: str | None = Field(default=None, max_length=128)
    endpoint_url: str | None = Field(default=None, min_length=12, max_length=2048)
    health_url: str | None = Field(default=None, max_length=2048)
    auth_method: AuthMethod | None = None
    auth_secret: str | None = Field(default=None, min_length=16, max_length=512, repr=False)
    approval_status: ApprovalStatus | None = None
    is_active: bool | None = None
    visibility: Visibility | None = None
    supported_languages: list[LanguageCode] | None = Field(default=None, min_length=1)
    capabilities: list[str] | None = Field(default=None, max_length=20)
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    accepts_history: bool | None = None
    timeout_seconds: float | None = Field(default=None, ge=1, le=120)
    max_concurrency: int | None = Field(default=None, ge=1, le=50)
    expected_revision: int | None = Field(default=None, ge=1)

    @field_validator("input_schema", "output_schema")
    @classmethod
    def _schemas(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _small_json(value, "schema") if value is not None else value

    @model_validator(mode="after")
    def _no_nulls(self) -> ExternalAgentPatch:
        # null means "clear" only where the column is optional; elsewhere omit the field instead.
        nullable = {"health_url", "backend_ref", "expected_revision"}
        bad = sorted(k for k in self.model_fields_set if k not in nullable and getattr(self, k) is None)
        if bad:
            raise ValueError(f"null is not allowed for: {', '.join(bad)} (omit the field to keep its value)")
        return self


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=1)
    reason: str | None = Field(default=None, max_length=500)


class ExternalAgentView(BaseModel):
    id: str
    slug: str
    agent_type: Literal["external_http"] = "external_http"
    name: str
    description: str
    category: str
    version: str
    developer_id: str
    backend_ref: str | None
    api_version: str
    endpoint_url: str
    health_url: str | None
    auth_method: AuthMethod
    auth_secret_configured: bool
    auth_secret_rotated_at: datetime | None
    approval_status: ApprovalStatus
    is_active: bool
    status: EffectiveStatus = Field(description="approved only when approval_status=approved and is_active=true")
    visibility: Visibility
    supported_languages: list[str]
    capabilities: list[str]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    accepts_history: bool
    timeout_seconds: float
    max_concurrency: int
    revision: int
    last_health_status: str | None
    last_health_at: datetime | None
    created_by: str
    updated_by: str
    created_at: datetime
    updated_at: datetime


class RegistrationResult(BaseModel):
    agent: ExternalAgentView
    created: bool
    issued_secret: str | None = Field(
        default=None, description="Returned ONCE when the engine generated or rotated an HMAC secret. "
                                  "Deliver it to the developer over a secure channel; it is never shown again.")


class ExternalAgentList(BaseModel):
    agents: list[ExternalAgentView]


class HealthCheckResult(BaseModel):
    slug: str
    ok: bool
    status: str
    checked_at: datetime


class GrantView(BaseModel):
    company_id: str
    created_at: datetime
    created_by: str


class GrantList(BaseModel):
    slug: str
    grants: list[GrantView]
