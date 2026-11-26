"""Credentials of third-party agents: encryption at rest, signing, pseudonymous ids.

* Secrets are encrypted with Fernet (AES-128-CBC + HMAC-SHA256) using ``EXTERNAL_AGENT_SECRETS_KEY``
  and are never returned by any API after they are issued.
* Requests to ``hmac_sha256`` agents carry ``X-Keme-Signature: v1=<hex>`` over
  ``"<timestamp>.<run_id>." + body`` so the developer can verify origin, integrity and freshness.
* Companies and users are sent to third parties only as per-agent pseudonymous references, so a
  developer can rate-limit or bill per company without learning marketplace ids, and two agents
  cannot correlate the same company.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from app.core.config import Settings
from app.core.errors import AppError

SIGNATURE_VERSION = "v1"


class RegistryNotConfigured(AppError):
    status_code = 503
    code = "registry_not_configured"


def _fernet(settings: Settings):
    from cryptography.fernet import Fernet

    if settings.external_agent_secrets_key is None:
        raise RegistryNotConfigured("EXTERNAL_AGENT_SECRETS_KEY is not configured on the AI Engine.")
    try:
        return Fernet(settings.external_agent_secrets_key.get_secret_value().encode("ascii"))
    except (ValueError, UnicodeError):
        raise RegistryNotConfigured("EXTERNAL_AGENT_SECRETS_KEY is not a valid Fernet key.") from None


def generate_secret() -> str:
    return "kms_" + secrets.token_urlsafe(32)


def encrypt_secret(settings: Settings, secret: str) -> str:
    return _fernet(settings).encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_secret(settings: Settings, token: str) -> str:
    from cryptography.fernet import InvalidToken

    try:
        return _fernet(settings).decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise RegistryNotConfigured("The stored agent credential cannot be decrypted (key changed?).") from None


def sign(secret: str, timestamp: str, run_id: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.{run_id}.".encode() + body, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_VERSION}={digest}"


def pseudonym(settings: Settings, agent_id: str, kind: str, value: str) -> str:
    """Stable, per-agent, non-reversible reference (e.g. for company or user)."""
    key_material = (settings.external_agent_secrets_key.get_secret_value()
                    if settings.external_agent_secrets_key else "unconfigured")
    key = hashlib.sha256(f"keme-pseudonym:{key_material}".encode()).digest()
    mac = hmac.new(key, f"{agent_id}:{kind}:{value}".encode(), hashlib.sha256).digest()
    return f"{kind[0]}_" + base64.b32encode(mac[:10]).decode("ascii").lower().rstrip("=")
