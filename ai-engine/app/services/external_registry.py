"""Registry of third-party (``external_http``) agents.

Backend 2 is the source of truth for moderation and publication; it pushes the decision
(``approval_status``) and the technical configuration here. The engine only refuses to run
anything that is not approved and active, it never approves or publishes on its own.

Writes are idempotent (``PUT``), versioned (``revision`` + optional ``expected_revision`` for
optimistic concurrency) and audited (``created_by`` / ``updated_by`` + structured logs).
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError, ForbiddenError, NotFoundError
from app.database.models import Company, ExternalAgent, ExternalAgentGrant
from app.schemas.external import (
    SLUG_PATTERN,
    ExternalAgentPatch,
    ExternalAgentUpsert,
    ExternalAgentView,
    GrantView,
)
from app.security.auth import Principal
from app.services.agent_secrets import encrypt_secret, generate_secret
from app.services.external_client import ExternalAgentClient
from app.services.ssrf import EndpointError, same_origin

logger = logging.getLogger("app.registry")
_SLUG_RE = re.compile(SLUG_PATTERN)


def effective_status(agent: ExternalAgent) -> str:
    if agent.approval_status != "approved":
        return agent.approval_status
    return "approved" if agent.is_active else "disabled"


def to_view(agent: ExternalAgent) -> ExternalAgentView:
    return ExternalAgentView(
        id=agent.id, slug=agent.slug, name=agent.name, description=agent.description, category=agent.category,
        version=agent.version, developer_id=agent.developer_id, backend_ref=agent.backend_ref,
        api_version=agent.api_version, endpoint_url=agent.endpoint_url, health_url=agent.health_url,
        auth_method=agent.auth_method, auth_secret_configured=bool(agent.auth_secret_encrypted),
        auth_secret_rotated_at=agent.auth_secret_rotated_at, approval_status=agent.approval_status,
        is_active=agent.is_active, status=effective_status(agent), visibility=agent.visibility,
        supported_languages=list(agent.supported_languages or []), capabilities=list(agent.capabilities or []),
        input_schema=dict(agent.input_schema or {}), output_schema=dict(agent.output_schema or {}),
        accepts_history=agent.accepts_history, timeout_seconds=agent.timeout_seconds,
        max_concurrency=agent.max_concurrency, revision=agent.revision, last_health_status=agent.last_health_status,
        last_health_at=agent.last_health_at, created_by=agent.created_by, updated_by=agent.updated_by,
        created_at=agent.created_at, updated_at=agent.updated_at,
    )


def get_agent(db: Session, slug: str) -> ExternalAgent:
    agent = db.scalar(select(ExternalAgent).where(ExternalAgent.slug == slug)) if _SLUG_RE.match(slug) else None
    if agent is None:
        raise NotFoundError("External agent not found", code="agent_not_found")
    return agent


def list_agents(db: Session) -> list[ExternalAgent]:
    return list(db.scalars(select(ExternalAgent).order_by(ExternalAgent.slug)))


# ── validation helpers ───────────────────────────────────────────────────────
def _check_slug(slug: str, reserved: set[str]) -> None:
    if not _SLUG_RE.match(slug):
        raise AppError("Invalid slug: use 2-64 characters a-z, 0-9 and '-', starting with a letter.",
                       code="validation_error", status_code=422)
    if slug in reserved:
        raise AppError("This slug belongs to a built-in agent.", code="slug_conflict", status_code=409)


def _check_revision(agent: ExternalAgent | None, expected: int | None) -> None:
    if expected is not None and (agent is None or agent.revision != expected):
        raise AppError("The agent was changed by someone else; reload it and retry.", code="revision_conflict",
                       status_code=409, details={"current_revision": agent.revision if agent else None})


def _validate_urls(client: ExternalAgentClient, endpoint_url: str, health_url: str | None) -> tuple[str, str | None]:
    # Static checks first (no DNS lookups for URLs that are refused anyway).
    if health_url and not same_origin(endpoint_url, health_url):
        raise EndpointError("health_url must be on the same host as endpoint_url.")
    endpoint = client.validate(endpoint_url)
    health = client.validate(health_url).url if health_url else None
    return endpoint.url, health


def _apply_secret(settings: Settings, agent: ExternalAgent, method: str, secret: str | None,
                  changed_method: bool) -> str | None:
    """Store a provided secret, or generate an HMAC secret when needed. Returns a newly issued one."""
    issued = None
    if secret:
        agent.auth_secret_encrypted = encrypt_secret(settings, secret)
        agent.auth_secret_rotated_at = datetime.now(UTC)
    elif not agent.auth_secret_encrypted or changed_method:
        if method == "bearer":
            raise AppError("auth_secret (the agent's bearer token) is required for auth_method=bearer.",
                           code="validation_error", status_code=422)
        issued = generate_secret()
        agent.auth_secret_encrypted = encrypt_secret(settings, issued)
        agent.auth_secret_rotated_at = datetime.now(UTC)
    return issued


# ── write operations ─────────────────────────────────────────────────────────
def upsert(db: Session, settings: Settings, client: ExternalAgentClient, *, actor: str, slug: str,
           body: ExternalAgentUpsert, reserved: set[str]) -> tuple[ExternalAgent, bool, str | None]:
    _check_slug(slug, reserved)
    agent = db.scalar(select(ExternalAgent).where(ExternalAgent.slug == slug))
    _check_revision(agent, body.expected_revision)
    endpoint_url, health_url = _validate_urls(client, body.endpoint_url, body.health_url)
    created = agent is None
    if created:
        agent = ExternalAgent(slug=slug, created_by=actor, revision=0)
        db.add(agent)
    elif agent.developer_id != body.developer_id:
        raise ForbiddenError("This slug is registered for another developer.", code="agent_owner_mismatch")
    changed_method = not created and agent.auth_method != body.auth_method
    fields = body.model_dump(exclude={"auth_secret", "expected_revision", "endpoint_url", "health_url"})
    for key, value in fields.items():
        setattr(agent, key, value)
    agent.endpoint_url, agent.health_url = endpoint_url, health_url
    agent.timeout_seconds = min(body.timeout_seconds, settings.external_agent_max_timeout_seconds)
    issued = _apply_secret(settings, agent, body.auth_method, body.auth_secret, changed_method)
    _touch(agent, actor)
    db.commit()
    logger.info("external_agent_upserted", extra={"agent_slug": slug, "actor": actor, "created": created,
                                                  "approval_status": agent.approval_status,
                                                  "revision": agent.revision})
    return agent, created, issued


def patch(db: Session, settings: Settings, client: ExternalAgentClient, *, actor: str, slug: str,
          body: ExternalAgentPatch) -> tuple[ExternalAgent, str | None]:
    agent = get_agent(db, slug)
    _check_revision(agent, body.expected_revision)
    changes = body.model_dump(exclude_unset=True, exclude={"auth_secret", "expected_revision"})
    endpoint_changed = "endpoint_url" in changes and changes["endpoint_url"] != agent.endpoint_url
    if "endpoint_url" in changes or "health_url" in changes:
        endpoint_url, health_url = _validate_urls(client, changes.get("endpoint_url", agent.endpoint_url),
                                                  changes.get("health_url", agent.health_url))
        changes["endpoint_url"], changes["health_url"] = endpoint_url, health_url
    if endpoint_changed and "approval_status" not in changes:
        changes["approval_status"] = "pending"  # a new destination must be re-approved explicitly
    if "timeout_seconds" in changes:
        changes["timeout_seconds"] = min(changes["timeout_seconds"], settings.external_agent_max_timeout_seconds)
    method = changes.get("auth_method", agent.auth_method)
    changed_method = method != agent.auth_method
    for key, value in changes.items():
        setattr(agent, key, value)
    issued = _apply_secret(settings, agent, method, body.auth_secret, changed_method) \
        if (body.auth_secret or changed_method) else None
    _touch(agent, actor)
    db.commit()
    logger.info("external_agent_patched", extra={"agent_slug": slug, "actor": actor, "fields": ",".join(sorted(changes)),
                                                 "approval_status": agent.approval_status, "revision": agent.revision})
    return agent, issued


def set_active(db: Session, *, actor: str, slug: str, active: bool, expected_revision: int | None) -> ExternalAgent:
    agent = get_agent(db, slug)
    _check_revision(agent, expected_revision)
    if active and agent.approval_status != "approved":
        raise AppError("Only approved agents can be enabled; update approval_status first.",
                       code="agent_not_approved", status_code=409)
    agent.is_active = active
    _touch(agent, actor)
    db.commit()
    logger.info("external_agent_enabled" if active else "external_agent_disabled",
                extra={"agent_slug": slug, "actor": actor, "revision": agent.revision})
    return agent


def rotate_secret(db: Session, settings: Settings, *, actor: str, slug: str) -> tuple[ExternalAgent, str]:
    agent = get_agent(db, slug)
    if agent.auth_method != "hmac_sha256":
        raise AppError("Only engine-generated HMAC secrets can be rotated here; send a new bearer token with PATCH.",
                       code="validation_error", status_code=422)
    issued = generate_secret()
    agent.auth_secret_encrypted = encrypt_secret(settings, issued)
    agent.auth_secret_rotated_at = datetime.now(UTC)
    _touch(agent, actor)
    db.commit()
    logger.info("external_agent_secret_rotated", extra={"agent_slug": slug, "actor": actor})
    return agent, issued


def record_health(db: Session, agent: ExternalAgent, status: str) -> None:
    agent.last_health_status = status[:32]
    agent.last_health_at = datetime.now(UTC)
    db.commit()


def _touch(agent: ExternalAgent, actor: str) -> None:
    agent.revision = (agent.revision or 0) + 1
    agent.updated_by = actor
    agent.updated_at = datetime.now(UTC)


# ── grants (restricted visibility) ───────────────────────────────────────────
def grant(db: Session, *, actor: str, slug: str, company_id: str) -> ExternalAgentGrant:
    agent = get_agent(db, slug)
    if not company_id or len(company_id) > 128:
        raise AppError("Invalid company id.", code="validation_error", status_code=422)
    existing = db.scalar(select(ExternalAgentGrant).where(ExternalAgentGrant.agent_id == agent.id,
                                                          ExternalAgentGrant.company_external_id == company_id))
    if existing:
        return existing
    row = ExternalAgentGrant(agent_id=agent.id, company_external_id=company_id, created_by=actor)
    db.add(row)
    db.commit()
    logger.info("external_agent_grant_added", extra={"agent_slug": slug, "actor": actor})
    return row


def revoke(db: Session, *, actor: str, slug: str, company_id: str) -> None:
    agent = get_agent(db, slug)
    row = db.scalar(select(ExternalAgentGrant).where(ExternalAgentGrant.agent_id == agent.id,
                                                     ExternalAgentGrant.company_external_id == company_id))
    if row is None:
        raise NotFoundError("Grant not found", code="grant_not_found")
    db.delete(row)
    db.commit()
    logger.info("external_agent_grant_revoked", extra={"agent_slug": slug, "actor": actor})


def list_grants(db: Session, slug: str) -> list[GrantView]:
    agent = get_agent(db, slug)
    rows = db.scalars(select(ExternalAgentGrant).where(ExternalAgentGrant.agent_id == agent.id)
                      .order_by(ExternalAgentGrant.created_at))
    return [GrantView(company_id=r.company_external_id, created_at=r.created_at, created_by=r.created_by) for r in rows]


# ── access from the run / catalog side ───────────────────────────────────────
def company_external_id(db: Session, principal: Principal) -> str:
    company = db.get(Company, principal.company_id)
    return (company.external_id if company and company.external_id else principal.company_id)


def can_see(db: Session, agent: ExternalAgent, principal: Principal) -> bool:
    if agent.visibility == "marketplace":
        return True
    company = db.get(Company, principal.company_id)
    if company is None or not company.external_id:
        return False
    return db.scalar(select(ExternalAgentGrant.id).where(
        ExternalAgentGrant.agent_id == agent.id,
        ExternalAgentGrant.company_external_id == company.external_id)) is not None


def visible_for_catalog(db: Session, principal: Principal) -> list[ExternalAgent]:
    """Approved, active agents this company may see (used by GET /agents)."""
    rows = db.scalars(select(ExternalAgent).where(ExternalAgent.approval_status == "approved",
                                                  ExternalAgent.is_active.is_(True)).order_by(ExternalAgent.slug))
    return [a for a in rows if can_see(db, a, principal)]


def find_runnable(db: Session, slug: str, principal: Principal) -> ExternalAgent | None:
    """Return the agent if this company may run it now; None if no such external agent.

    Raises 403 with a precise code when the agent exists but must not run.
    """
    if not _SLUG_RE.match(slug):
        return None
    agent = db.scalar(select(ExternalAgent).where(ExternalAgent.slug == slug))
    if agent is None:
        return None
    if not can_see(db, agent, principal):
        # A private agent is indistinguishable from a missing one for companies without a grant.
        raise NotFoundError("Agent not found.", code="agent_not_found")
    if agent.approval_status != "approved":
        raise ForbiddenError("This agent is not approved.", code="agent_not_approved")
    if not agent.is_active:
        raise ForbiddenError("This agent is disabled.", code="agent_disabled")
    return agent
