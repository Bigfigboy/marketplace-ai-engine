"""Registry API for third-party (``external_http``) agents.

Authenticated with registry tokens only (see ``app.security.registry_auth``): the trusted
Backend 2 server or a platform operator. Business and developer tokens are rejected here.
There is no endpoint that lets anyone register a URL and immediately run it: an agent runs only
after Backend 2 sets ``approval_status=approved``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response, Security, status
from fastapi.security import HTTPBearer
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import DB
from app.core.errors import AuthError
from app.schemas.common import ErrorResponse
from app.schemas.external import (
    SLUG_PATTERN,
    ExternalAgentList,
    ExternalAgentPatch,
    ExternalAgentUpsert,
    GrantList,
    HealthCheckResult,
    RegistrationResult,
    StatusChange,
)
from app.security.registry_auth import READ_SCOPE, WRITE_SCOPE, RegistryActor
from app.services import external_registry as svc
from app.services.agent_secrets import decrypt_secret
from app.services.external_client import ExternalCallTarget

_bearer = HTTPBearer(auto_error=False, description="Registry token (REGISTRY_JWT_SECRET, aud ai-engine-registry)")


def get_actor(request: Request, _b=Security(_bearer)) -> RegistryActor:
    actor = getattr(request.state, "registry_actor", None)
    if actor is None:  # defence in depth if middleware is misconfigured
        raise AuthError("Authentication required", code="auth_required")
    return actor


def reader(actor: RegistryActor = Depends(get_actor)) -> RegistryActor:
    actor.require(READ_SCOPE if READ_SCOPE in actor.scopes else WRITE_SCOPE)
    return actor


def writer(actor: RegistryActor = Depends(get_actor)) -> RegistryActor:
    actor.require(WRITE_SCOPE)
    return actor


Slug = Annotated[str, Path(pattern=SLUG_PATTERN, max_length=64)]
ERRORS = {code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 429, 503)}
router = APIRouter(prefix="/registry/external-agents", tags=["registry"], responses=ERRORS)


def _reserved(request: Request) -> set[str]:
    return set(request.app.state.registry.slugs())


@router.get("", response_model=ExternalAgentList, summary="List registered third-party agents")
def list_external(db: Session = DB, actor: RegistryActor = Depends(reader)) -> ExternalAgentList:
    return ExternalAgentList(agents=[svc.to_view(a) for a in svc.list_agents(db)])


@router.get("/{slug}", response_model=RegistrationResult, summary="Configuration and state (secrets are never returned)")
def get_external(slug: Slug, db: Session = DB, actor: RegistryActor = Depends(reader)) -> RegistrationResult:
    return RegistrationResult(agent=svc.to_view(svc.get_agent(db, slug)), created=False)


@router.put("/{slug}", response_model=RegistrationResult, summary="Register or replace an agent (idempotent)")
def put_external(slug: Slug, body: ExternalAgentUpsert, request: Request, response: Response, db: Session = DB,
                 actor: RegistryActor = Depends(writer)) -> RegistrationResult:
    state = request.app.state
    agent, created, issued = svc.upsert(db, state.settings, state.external_client, actor=actor.sub, slug=slug,
                                        body=body, reserved=_reserved(request))
    if created:
        response.status_code = status.HTTP_201_CREATED
    return RegistrationResult(agent=svc.to_view(agent), created=created, issued_secret=issued)


@router.patch("/{slug}", response_model=RegistrationResult, summary="Update part of the configuration")
def patch_external(slug: Slug, body: ExternalAgentPatch, request: Request, db: Session = DB,
                   actor: RegistryActor = Depends(writer)) -> RegistrationResult:
    state = request.app.state
    agent, issued = svc.patch(db, state.settings, state.external_client, actor=actor.sub, slug=slug, body=body)
    return RegistrationResult(agent=svc.to_view(agent), created=False, issued_secret=issued)


@router.post("/{slug}/disable", response_model=RegistrationResult, summary="Disable (runs are refused immediately)")
def disable_external(slug: Slug, body: StatusChange | None = None, db: Session = DB,
                     actor: RegistryActor = Depends(writer)) -> RegistrationResult:
    agent = svc.set_active(db, actor=actor.sub, slug=slug, active=False,
                           expected_revision=body.expected_revision if body else None)
    return RegistrationResult(agent=svc.to_view(agent), created=False)


@router.post("/{slug}/enable", response_model=RegistrationResult, summary="Re-activate an approved agent")
def enable_external(slug: Slug, body: StatusChange | None = None, db: Session = DB,
                    actor: RegistryActor = Depends(writer)) -> RegistrationResult:
    agent = svc.set_active(db, actor=actor.sub, slug=slug, active=True,
                           expected_revision=body.expected_revision if body else None)
    return RegistrationResult(agent=svc.to_view(agent), created=False)


@router.post("/{slug}/rotate-secret", response_model=RegistrationResult, summary="Issue a new HMAC secret (shown once)")
def rotate_external_secret(slug: Slug, request: Request, db: Session = DB,
                           actor: RegistryActor = Depends(writer)) -> RegistrationResult:
    agent, issued = svc.rotate_secret(db, request.app.state.settings, actor=actor.sub, slug=slug)
    return RegistrationResult(agent=svc.to_view(agent), created=False, issued_secret=issued)


@router.post("/{slug}/health-check", response_model=HealthCheckResult,
             summary="Call the agent's health URL (or validate the run endpoint) through the SSRF-safe client")
async def health_external(slug: Slug, request: Request, db: Session = DB,
                          actor: RegistryActor = Depends(writer)) -> HealthCheckResult:
    state = request.app.state

    def _check() -> HealthCheckResult:
        agent = svc.get_agent(db, slug)
        if agent.health_url:
            target = ExternalCallTarget(agent_id=agent.id, slug=agent.slug, endpoint_url=agent.endpoint_url,
                                        auth_method=agent.auth_method,
                                        secret=decrypt_secret(state.settings, agent.auth_secret_encrypted or ""),
                                        timeout_seconds=min(10.0, agent.timeout_seconds),
                                        max_concurrency=agent.max_concurrency)
            ok, detail = state.external_client.health(target, agent.health_url)
        else:  # no health URL: at least re-check that the endpoint still resolves to public addresses
            try:
                state.external_client.validate(agent.endpoint_url)
                ok, detail = True, "endpoint_valid_no_health_url"
            except Exception as exc:  # noqa: BLE001 - reported as status, never raised
                ok, detail = False, getattr(exc, "code", "endpoint_invalid")
        svc.record_health(db, agent, detail)
        return HealthCheckResult(slug=slug, ok=ok, status=detail, checked_at=datetime.now(UTC))

    return await run_in_threadpool(_check)


@router.get("/{slug}/grants", response_model=GrantList, summary="Companies allowed to run a restricted agent")
def list_external_grants(slug: Slug, db: Session = DB, actor: RegistryActor = Depends(reader)) -> GrantList:
    return GrantList(slug=slug, grants=svc.list_grants(db, slug))


@router.put("/{slug}/grants/{company_id}", status_code=204, summary="Allow a company (marketplace id) to run it")
def add_external_grant(slug: Slug, company_id: Annotated[str, Path(min_length=1, max_length=128)],
                       db: Session = DB, actor: RegistryActor = Depends(writer)) -> Response:
    svc.grant(db, actor=actor.sub, slug=slug, company_id=company_id)
    return Response(status_code=204)


@router.delete("/{slug}/grants/{company_id}", status_code=204, summary="Revoke a company's access")
def remove_external_grant(slug: Slug, company_id: Annotated[str, Path(min_length=1, max_length=128)],
                          db: Session = DB, actor: RegistryActor = Depends(writer)) -> Response:
    svc.revoke(db, actor=actor.sub, slug=slug, company_id=company_id)
    return Response(status_code=204)
