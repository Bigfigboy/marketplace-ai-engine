"""Authentication for the agent registry (``/registry/*``).

Only the trusted Backend 2 server (or a platform operator holding the registry secret) may
register or change third-party agents. Registry tokens are deliberately different from the
per-company tokens used to run agents:

* signed with a **separate** secret ``REGISTRY_JWT_SECRET`` (HS256), so the secret that mints
  business tokens cannot mint registry tokens and vice versa;
* audience ``REGISTRY_JWT_AUDIENCE`` (default ``ai-engine-registry``), issuer
  ``REGISTRY_JWT_ISSUER`` (default: ``JWT_ISSUER``);
* required claims ``sub`` (the moderator / service actor id, kept in the audit fields),
  ``exp``, ``iat`` and ``scope`` (space-separated: ``registry:read`` and/or ``registry:write``);
* short-lived: ``exp - iat`` may not exceed ``REGISTRY_TOKEN_MAX_TTL_SECONDS``.
Business tokens are rejected here; registry tokens are rejected everywhere else.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import Settings
from app.core.errors import AppError, AuthError, ForbiddenError

READ_SCOPE = "registry:read"
WRITE_SCOPE = "registry:write"


@dataclass(frozen=True)
class RegistryActor:
    sub: str
    scopes: frozenset[str]

    @property
    def rate_limit_key(self) -> str:
        return f"registry:{self.sub}"

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise ForbiddenError(f"The registry token lacks the '{scope}' scope.", code="registry_scope_missing")


def authenticate_registry(settings: Settings, credential: str) -> RegistryActor:
    import jwt

    if settings.registry_secret_problem is not None:
        raise AppError("The agent registry is not configured on this AI Engine (REGISTRY_JWT_SECRET).",
                       code="registry_not_configured", status_code=503)
    try:
        claims = jwt.decode(
            credential,
            settings.registry_jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            audience=settings.registry_jwt_audience,
            issuer=settings.registry_jwt_issuer or settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub"], "verify_iss": bool(settings.registry_jwt_issuer
                                                                          or settings.jwt_issuer)},
            leeway=30,
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Token expired", code="token_expired") from exc
    except jwt.PyJWTError as exc:
        raise AuthError("Invalid credentials", code="invalid_credentials") from exc
    if int(claims["exp"]) - int(claims["iat"]) > settings.registry_token_max_ttl_seconds:
        raise AuthError("Registry token lifetime is too long", code="invalid_credentials")
    sub = str(claims.get("sub") or "").strip()
    scope = claims.get("scope", "")
    scopes = frozenset(scope.split()) if isinstance(scope, str) else frozenset()
    if not sub or len(sub) > 128 or not scopes & {READ_SCOPE, WRITE_SCOPE}:
        raise AuthError("Invalid credentials", code="invalid_credentials")
    return RegistryActor(sub=sub, scopes=scopes)
