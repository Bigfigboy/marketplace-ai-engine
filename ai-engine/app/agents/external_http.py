"""``external_http`` agent: runs an approved third-party agent over HTTPS.

The developer's code never runs on Keme AI servers. The engine sends the minimum data needed
(message, language, options; chat history only if the agent opted in; pseudonymous company and
user references) and returns the answer in the standard Keme AI response format. Files and
company documents are never sent to third parties in this version.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.agents.base import AgentContext, AgentResult, BaseAgent
from app.core.config import Settings
from app.core.errors import AppError
from app.database.models import ExternalAgent
from app.schemas.common import AgentInfo, RunRequest
from app.services.agent_secrets import decrypt_secret, pseudonym
from app.services.external_client import ExternalAgentClient, ExternalCallTarget

MAX_OPTIONS_BYTES = 8 * 1024


class ExternalOptions(BaseModel):
    """Options are passed through to the developer (validated against their schema by them)."""

    model_config = ConfigDict(extra="allow")


class ExternalOutput(BaseModel):
    """``data`` is defined by the developer's ``output_schema``."""

    model_config = ConfigDict(extra="allow")


class ExternalHttpAgent(BaseAgent):
    agent_type = "external_http"
    options_model = ExternalOptions
    output_model = ExternalOutput
    accepted_file_purposes = ()
    max_files = 0

    def __init__(self, config: ExternalAgent, client: ExternalAgentClient, settings: Settings,
                 company_ref: str) -> None:
        self.config = config
        self.client = client
        self.settings = settings
        self.company_ref = company_ref
        self.id = config.id
        self.slug = config.slug
        self.name = config.name
        self.description = config.description
        self.version = config.version
        self.category = config.category
        self.supported_languages = tuple(config.supported_languages or ("ru", "kk", "en"))
        self.capabilities = tuple(config.capabilities or ())

    # Metadata in the same shape as built-in agents (Backend 2 builds catalog cards from it).
    def info(self) -> AgentInfo:
        return external_info(self.config)

    def parse_options(self, options: dict[str, Any]) -> BaseModel:
        if len(json.dumps(options, ensure_ascii=False)) > MAX_OPTIONS_BYTES:
            raise AppError("Options are too large for a third-party agent.", code="validation_error", status_code=422)
        return ExternalOptions.model_validate(options)

    def run(self, message: str, options: BaseModel, ctx: AgentContext) -> AgentResult:
        config = self.config
        payload: dict[str, Any] = {
            "api_version": config.api_version,
            "run_id": ctx.run_id,
            "agent": config.slug,
            "message": message,
            "language": ctx.language,
            "options": options.model_dump(),
            "context": {
                "company_ref": pseudonym(self.settings, config.id, "company", self.company_ref),
                "user_ref": pseudonym(self.settings, config.id, "user", ctx.principal.user_id),
                "requested_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        }
        if config.accepts_history and ctx.history:
            payload["history"] = [{"role": h.role, "content": h.content} for h in ctx.history]
        target = ExternalCallTarget(
            agent_id=config.id, slug=config.slug, endpoint_url=config.endpoint_url, auth_method=config.auth_method,
            secret=decrypt_secret(self.settings, config.auth_secret_encrypted or ""),
            timeout_seconds=min(config.timeout_seconds, self.settings.external_agent_max_timeout_seconds),
            max_concurrency=config.max_concurrency)
        result = self.client.call(target, payload, run_id=ctx.run_id, deadline=ctx.deadline)
        reply = result.response
        ctx.llm_mode = "none"          # the engine itself made no LLM call
        ctx.model = None
        ctx.input_tokens += reply.usage.input_tokens   # as reported by the developer (informational)
        ctx.output_tokens += reply.usage.output_tokens
        ctx.external_request_id = result.external_request_id
        return AgentResult(response=reply.response, status=reply.status, data=reply.data,
                           warnings=[f"agent:{w}" for w in reply.warnings])


def external_info(config: ExternalAgent) -> AgentInfo:
    input_schema = RunRequest.model_json_schema()
    input_schema["properties"]["options"] = config.input_schema or {"type": "object"}
    input_schema["title"] = f"{config.slug}_run_request"
    return AgentInfo(
        id=config.id, slug=config.slug, name=config.name, description=config.description, version=config.version,
        category=config.category, supported_languages=list(config.supported_languages or []),  # type: ignore[arg-type]
        capabilities=list(config.capabilities or []), input_schema=input_schema,
        output_schema=config.output_schema or {"type": "object"}, accepted_file_purposes=[],
        agent_type="external_http", developer_id=config.developer_id,
    )
