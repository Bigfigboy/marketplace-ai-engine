"""Third-party (external_http) agents: registry, execution, SSRF, security, Backend 2 compatibility.

No real network: the engine's external client uses an in-process ``httpx.MockTransport`` and a fake
DNS resolver. The "developer's server" is either a scripted handler or the example agent
(examples/third_party_agent/agent_app.py) mounted in-process. All data is fictional.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Callable
from typing import Literal
from urllib.parse import urlsplit

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel, Field

from app.services.external_client import ExternalAgentClient
from tests.conftest import KB_COFFEE_RU, ScriptedLLM

ENGINE_SECRET = "test-engine-secret-not-a-real-one-0123456789abcdef"
REGISTRY_SECRET = "test-registry-secret-not-a-real-one-0123456789ab"
AUD, ISS, REG_AUD = "ai-engine", "marketplace-backend", "ai-engine-registry"
HOST, PUBLIC_IP = "fin-agent.devhost.kz", "93.184.216.34"
ENDPOINT = f"https://{HOST}/keme/run"
DEVELOPER = "dev-" + str(uuid.uuid4())


# ── tokens ───────────────────────────────────────────────────────────────────
def business_token(company: str, user: str | None = None, role: str = "admin", ttl: int = 300,
                   secret: str = ENGINE_SECRET) -> dict[str, str]:
    now = int(time.time())
    claims = {"sub": user or "user-" + company, "company_id": company, "role": role, "aud": AUD, "iss": ISS,
              "iat": now, "exp": now + ttl}
    return {"Authorization": "Bearer " + jwt.encode(claims, secret, algorithm="HS256")}


def registry_token(scope: str = "registry:read registry:write", ttl: int = 300, secret: str = REGISTRY_SECRET,
                   aud: str = REG_AUD, sub: str = "moderator-1") -> dict[str, str]:
    now = int(time.time())
    claims = {"sub": sub, "scope": scope, "aud": aud, "iss": ISS, "iat": now, "exp": now + ttl}
    return {"Authorization": "Bearer " + jwt.encode(claims, secret, algorithm="HS256")}


# ── fake network ─────────────────────────────────────────────────────────────
class FakeNet:
    """DNS + HTTPS server stand-in. Records every request that would leave the engine."""

    def __init__(self) -> None:
        self.dns: dict[str, list[str]] = {HOST: [PUBLIC_IP]}
        self.handler: Callable[[httpx.Request], httpx.Response] = lambda r: httpx.Response(
            200, json={"response": "Готово.", "status": "success"})
        self.requests: list[httpx.Request] = []

    def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.dns:
            raise OSError("NXDOMAIN")
        return list(self.dns[host])

    def transport(self) -> httpx.MockTransport:
        def _handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)
        return httpx.MockTransport(_handle)


@pytest.fixture
def ext(make_env):
    def factory(**overrides):
        net = FakeNet()
        settings = dict(jwt_secret=ENGINE_SECRET, jwt_audience=AUD, jwt_issuer=ISS,
                        registry_jwt_secret=REGISTRY_SECRET, external_agent_secrets_key=Fernet.generate_key().decode(),
                        rate_limit_per_minute=1000)
        settings.update(overrides)
        env = make_env(**settings)
        env.client.app.state.external_client = ExternalAgentClient(env.settings, transport=net.transport(),
                                                                   resolver=net.resolve)
        env.net = net
        return env
    return factory


def config(**overrides) -> dict:
    body = {"name": "AI Financial Document Assistant", "description": "Fictional demo agent",
            "category": "finance", "version": "1.0.0", "developer_id": DEVELOPER, "backend_ref": "submission-1",
            "endpoint_url": ENDPOINT, "health_url": f"https://{HOST}/health", "auth_method": "hmac_sha256",
            "approval_status": "approved", "supported_languages": ["ru", "kk", "en"],
            "capabilities": ["invoice_totals"], "input_schema": {"type": "object", "properties": {}},
            "output_schema": {"type": "object", "properties": {"total_kzt": {"type": "number"}}}}
    body.update(overrides)
    return body


def register(env, slug: str = "fin-docs", **overrides):
    return env.client.put(f"/registry/external-agents/{slug}", headers=registry_token(), json=config(**overrides))


def run(env, headers, slug: str = "fin-docs", **body):
    return env.client.post(f"/agents/{slug}/run", headers=headers, json={"message": "Счёт на 15 000 ₸", **body})


def verify(secret: str, request: httpx.Request) -> bool:
    ts, run_id = request.headers["x-keme-timestamp"], request.headers["x-keme-run-id"]
    expected = "v1=" + hmac.new(secret.encode(), f"{ts}.{run_id}.".encode() + request.content, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, request.headers.get("x-keme-signature", ""))


# ── Backend 2 response models (replicated from marketplace-backend-2/backend/app/engine_models.py) ──
class B2Usage(BaseModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    estimated_cost: float | None = Field(default=None, ge=0)
    currency: Literal["USD"]


class B2Execution(BaseModel):
    run_id: uuid.UUID
    agent: str
    agent_version: str
    status: Literal["success", "escalation_required", "blocked"]
    response: str
    language: Literal["ru", "kk", "en"]
    sources: list[dict]
    usage: B2Usage
    execution_time_ms: int = Field(ge=0)
    mode: Literal["mock", "none", "openai", "groq", "gemini", "openrouter", "ollama"]
    model: str | None
    data: dict | None
    warnings: list[str]


class B2RunMetadata(BaseModel):
    id: uuid.UUID
    agent_slug: str
    agent_version: str
    status: Literal["running", "success", "escalation_required", "blocked", "rejected", "error"]
    llm_mode: Literal["mock", "none", "openai", "groq", "gemini", "openrouter", "ollama"] | None = None
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    execution_time_ms: int = Field(ge=0)


# ── 1–2. Registration and its authorization ──────────────────────────────────
def test_register_approved_agent(ext):
    env = ext()
    r = register(env)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["created"] is True and body["issued_secret"].startswith("kms_")
    view = body["agent"]
    assert view["status"] == "approved" and view["agent_type"] == "external_http"
    assert view["auth_secret_configured"] is True and "auth_secret" not in view and "issued_secret" not in view
    assert view["revision"] == 1 and view["updated_by"] == "moderator-1"
    # Idempotent re-registration keeps the secret and bumps the revision.
    again = register(env)
    assert again.status_code == 200 and again.json()["issued_secret"] is None and again.json()["agent"]["revision"] == 2
    # Approved agent appears in the business catalog with metadata Backend 2 needs.
    agents = env.client.get("/agents", headers=business_token("biz-1")).json()["agents"]
    card = next(a for a in agents if a["slug"] == "fin-docs")
    assert card["agent_type"] == "external_http" and card["developer_id"] == DEVELOPER
    for key in ("slug", "version", "supported_languages", "capabilities", "accepted_file_purposes",
                "input_schema", "output_schema"):
        assert key in card
    assert card["accepted_file_purposes"] == []


def test_registration_requires_registry_credentials(ext, make_env):
    env = ext()
    url = "/registry/external-agents/fin-docs"
    assert env.client.put(url, json=config()).status_code == 401                              # no token
    r = env.client.put(url, headers=business_token("biz-1", role="admin"), json=config())        # business token
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"
    r = env.client.put(url, headers=registry_token(secret=ENGINE_SECRET), json=config())        # wrong secret
    assert r.status_code == 401
    r = env.client.put(url, headers=registry_token(aud=AUD), json=config())                     # wrong audience
    assert r.status_code == 401
    r = env.client.put(url, headers=registry_token(scope="registry:read"), json=config())       # read-only
    assert r.status_code == 403 and r.json()["error"]["code"] == "registry_scope_missing"
    r = env.client.put(url, headers=registry_token(ttl=7200), json=config())                    # too long-lived
    assert r.status_code == 401
    r = env.client.put(url, headers=registry_token(ttl=-120), json=config())                    # expired
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_expired"
    # A registry token cannot run agents or read company data.
    register(env)
    assert run(env, registry_token()).status_code == 401
    assert env.client.get("/runs", headers=registry_token()).status_code == 401
    # Registry disabled when no secret is configured.
    off = make_env(jwt_secret=ENGINE_SECRET, registry_jwt_secret=None)
    r = off.client.get("/registry/external-agents", headers=registry_token())
    assert r.status_code == 503 and r.json()["error"]["code"] == "registry_not_configured"


def test_registration_validation(ext):
    env = ext()
    assert register(env, slug="marketing").status_code == 409                                   # builtin slug
    assert register(env, slug="Bad_Slug").status_code == 422
    r = register(env, auth_method="bearer")                                                     # bearer needs a token
    assert r.status_code == 422
    assert register(env).status_code == 201
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(),
                       json=config(developer_id="someone-else"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "agent_owner_mismatch"
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(), json=config(expected_revision=7))
    assert r.status_code == 409 and r.json()["error"]["code"] == "revision_conflict"
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(),
                       json=config(health_url="https://other-host.devhost.kz/health"))
    assert r.status_code == 422                                                                 # health on other host
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(), json=config(extra="x"))
    assert r.status_code == 422                                                                 # unknown fields


# ── 3–4. Successful run and response contract ────────────────────────────────
def test_successful_run_and_standard_response(ext):
    env = ext()
    secret = register(env).json()["issued_secret"]
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["signature_ok"] = verify(secret, request)
        seen["payload"] = json.loads(request.content)
        seen["request"] = request
        return httpx.Response(200, headers={"X-Request-ID": "dev-req-42"},
                              json={"response": "Итого 15 000 ₸.", "status": "success",
                                    "data": {"total_kzt": 15000}, "usage": {"input_tokens": 12, "output_tokens": 5}})
    env.net.handler = handler
    r = run(env, business_token("biz-1"), history=[{"role": "user", "content": "Привет"}], options={"currency": "KZT"})
    assert r.status_code == 200, r.text
    body = r.json()
    B2Execution.model_validate(body)                       # Backend 2 accepts it unchanged
    assert body["status"] == "success" and body["agent"] == "fin-docs" and body["agent_type"] == "external_http"
    assert body["mode"] == "none" and body["model"] is None and body["data"] == {"total_kzt": 15000}
    assert body["usage"] == {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17, "estimated_cost": 0.0,
                             "currency": "USD"}
    assert seen["signature_ok"] is True
    payload = seen["payload"]
    assert set(payload) == {"api_version", "run_id", "agent", "message", "language", "options", "context"}
    assert payload["run_id"] == body["run_id"] and payload["options"] == {"currency": "KZT"}
    assert "history" not in payload                                        # not sent unless the agent opted in
    assert payload["context"]["company_ref"].startswith("c_") and "biz-1" not in json.dumps(payload)
    req = seen["request"]
    assert req.url.host == PUBLIC_IP and req.headers["host"] == HOST       # pinned IP, original Host
    assert req.extensions.get("sni_hostname") == HOST                      # TLS name check against the host
    for header in ("authorization", "cookie", "x-api-key"):
        assert header not in req.headers                                   # no engine or user credentials
    assert ENGINE_SECRET not in req.content.decode() and REGISTRY_SECRET not in req.content.decode()


def test_history_sent_only_when_agent_opted_in(ext):
    env = ext()
    register(env, accepts_history=True)
    captured = {}
    env.net.handler = lambda r: (captured.setdefault("p", json.loads(r.content)),
                                 httpx.Response(200, json={"response": "ok"}))[1]
    assert run(env, business_token("biz-1"), history=[{"role": "user", "content": "Привет"}]).status_code == 200
    assert captured["p"]["history"] == [{"role": "user", "content": "Привет"}]


def test_files_and_large_options_are_not_sent(ext):
    env = ext()
    register(env)
    fid = env.upload(business_token("biz-1"), "kb.txt", KB_COFFEE_RU.encode()).json()["id"]
    r = run(env, business_token("biz-1"), file_ids=[fid])
    assert r.status_code == 422 and r.json()["error"]["code"] == "external_agent_files_not_supported"
    r = run(env, business_token("biz-1"), options={"blob": "x" * 10_000})
    assert r.status_code == 422
    assert env.net.requests == []


# ── 5–8. Status and access control ───────────────────────────────────────────
def test_disable_enable(ext):
    env = ext()
    register(env)
    r = env.client.post("/registry/external-agents/fin-docs/disable", headers=registry_token())
    assert r.status_code == 200 and r.json()["agent"]["status"] == "disabled"
    r = run(env, business_token("biz-1"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "agent_disabled"
    assert env.client.get("/agents/fin-docs", headers=business_token("biz-1")).status_code == 404
    assert all(a["slug"] != "fin-docs" for a in env.client.get("/agents", headers=business_token("biz-1")).json()["agents"])
    assert env.client.post("/registry/external-agents/fin-docs/enable", headers=registry_token()).status_code == 200
    assert run(env, business_token("biz-1")).status_code == 200
    assert len(env.net.requests) == 1


@pytest.mark.parametrize("approval", ["pending", "rejected"])
def test_unapproved_agent_cannot_run(ext, approval):
    env = ext()
    register(env, approval_status=approval)
    r = run(env, business_token("biz-1"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "agent_not_approved"
    assert env.client.get("/agents/fin-docs", headers=business_token("biz-1")).status_code == 404
    r = env.client.post("/registry/external-agents/fin-docs/enable", headers=registry_token())
    assert r.status_code == 409                       # engine cannot approve on its own
    assert env.net.requests == []


def test_endpoint_change_requires_reapproval(ext):
    env = ext()
    register(env)
    env.net.dns["new-host.devhost.kz"] = [PUBLIC_IP]
    r = env.client.patch("/registry/external-agents/fin-docs", headers=registry_token(),
                         json={"endpoint_url": "https://new-host.devhost.kz/keme/run", "health_url": None})
    assert r.status_code == 200 and r.json()["agent"]["approval_status"] == "pending"
    assert run(env, business_token("biz-1")).status_code == 403


def test_restricted_agent_needs_grant(ext):
    env = ext()
    register(env, visibility="restricted")
    r = run(env, business_token("biz-other"))
    # Access denied, but answered exactly like a missing agent so private slugs cannot be enumerated.
    missing = run(env, business_token("biz-other"), slug="no-such-agent")
    assert r.status_code == missing.status_code == 404
    assert r.json()["error"]["code"] == missing.json()["error"]["code"] == "agent_not_found"
    assert env.client.get("/agents/fin-docs", headers=business_token("biz-other")).status_code == 404
    assert env.client.put("/registry/external-agents/fin-docs/grants/biz-1", headers=registry_token()).status_code == 204
    assert run(env, business_token("biz-1")).status_code == 200
    assert run(env, business_token("biz-other")).status_code == 404
    grants = env.client.get("/registry/external-agents/fin-docs/grants", headers=registry_token()).json()["grants"]
    assert [g["company_id"] for g in grants] == ["biz-1"]
    assert env.client.delete("/registry/external-agents/fin-docs/grants/biz-1", headers=registry_token()).status_code == 204
    assert run(env, business_token("biz-1")).status_code == 404


def test_company_isolation_of_external_runs(ext):
    env = ext()
    register(env)
    run_id = run(env, business_token("biz-1")).json()["run_id"]
    assert env.client.get(f"/runs/{run_id}", headers=business_token("biz-2")).status_code == 404
    assert env.client.get(f"/runs/{run_id}", headers=business_token("biz-1")).status_code == 200


# ── 9–10. Business JWT ───────────────────────────────────────────────────────
def test_invalid_and_expired_business_jwt(ext):
    env = ext()
    register(env)
    r = run(env, business_token("biz-1", secret="wrong-secret-wrong-secret-wrong-secret"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"
    r = run(env, business_token("biz-1", ttl=-120))
    assert r.status_code == 401 and r.json()["error"]["code"] == "token_expired"
    assert env.net.requests == []


# ── 11–14, 19. External API failures ─────────────────────────────────────────
@pytest.mark.parametrize("response,status,code", [
    (httpx.Response(500, json={"error": "boom"}), 502, "external_agent_unavailable"),
    (httpx.Response(503, text="down"), 502, "external_agent_unavailable"),
    (httpx.Response(401, json={"detail": "invalid signature"}), 502, "external_agent_auth_failed"),
    (httpx.Response(403, json={}), 502, "external_agent_auth_failed"),
    (httpx.Response(400, json={"detail": "bad"}), 502, "external_agent_rejected_request"),
    (httpx.Response(200, text="<html>not json</html>"), 502, "external_agent_invalid_response"),
    (httpx.Response(200, json=["not", "an", "object"]), 502, "external_agent_invalid_response"),
    (httpx.Response(200, json={"status": "success"}), 502, "external_agent_invalid_response"),        # no response
    (httpx.Response(200, json={"response": "x", "status": "approved"}), 502, "external_agent_invalid_response"),
    (httpx.Response(200, json={"response": "x" * 300_000}), 502, "external_agent_response_too_large"),
])
def test_external_api_errors(ext, response, status, code):
    env = ext()
    register(env)
    env.net.handler = lambda r: response
    r = run(env, business_token("biz-1"))
    assert r.status_code == status and r.json()["error"]["code"] == code
    err = r.json()["error"]
    assert HOST not in r.text and PUBLIC_IP not in r.text and "boom" not in r.text   # no internals leaked
    run_row = env.client.get(f"/runs/{err['details']['run_id']}", headers=business_token("biz-1")).json()
    assert run_row["status"] == "error" and run_row["error_code"] == code and run_row["agent_type"] == "external_http"
    assert len(env.net.requests) == 1                                                  # never retried


def test_streamed_response_without_length_is_capped(ext):
    env = ext(external_agent_max_response_bytes=2048)
    register(env)

    async def stream():                  # the engine reads agents asynchronously (hard deadline)
        for _ in range(100):
            yield b"x" * 100
    env.net.handler = lambda r: httpx.Response(200, content=stream())
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_response_too_large"


def test_external_timeout(ext):
    env = ext()
    register(env)

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)
    env.net.handler = handler
    r = run(env, business_token("biz-1"))
    assert r.status_code == 504 and r.json()["error"]["code"] == "external_agent_timeout"


def test_external_unreachable_and_rate_limited(ext):
    env = ext()
    register(env)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)
    env.net.handler = refused
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_unavailable"
    env.net.handler = lambda r: httpx.Response(429, headers={"Retry-After": "30"}, json={})
    r = run(env, business_token("biz-1"))
    assert r.status_code == 429 and r.json()["error"]["code"] == "external_agent_rate_limited"
    assert r.headers["Retry-After"] == "30"


def test_wrong_secret_is_rejected_by_agent(ext):
    """The example agent verifies the HMAC signature; a stale secret yields auth_failed."""
    from fastapi.testclient import TestClient

    from examples.third_party_agent import agent_app

    env = ext()
    register(env)
    agent = TestClient(agent_app.app)
    env.net.handler = _bridge(agent)
    agent_app.os.environ["KEME_AGENT_SECRET"] = "kms_this_is_not_the_issued_secret_000000"
    try:
        r = run(env, business_token("biz-1"))
    finally:
        agent_app.os.environ.pop("KEME_AGENT_SECRET", None)
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_auth_failed"


# ── 15–18. SSRF ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("url", [
    "https://localhost/run", "https://127.0.0.1/run", "https://[::1]/run", "https://2130706433/run",
    "https://0x7f000001/run", "https://10.0.0.5/run", "https://192.168.1.10/run", "https://169.254.169.254/latest",
    "https://metadata.google.internal/computeMetadata", "https://ai-engine-demo/run", "https://svc.internal/run",
    "http://fin-agent.devhost.kz/keme/run", "https://user:pass@fin-agent.devhost.kz/run",
    "https://fin-agent.devhost.kz:8443/run", "https://host.docker.internal/run",
])
def test_ssrf_rejected_at_registration(ext, url):
    env = ext()
    r = register(env, endpoint_url=url, health_url=None)
    assert r.status_code == 422, (url, r.text)
    assert env.net.requests == []


@pytest.mark.parametrize("addresses", [["127.0.0.1"], ["10.1.2.3"], ["172.16.0.9"], ["192.168.0.2"],
                                       ["169.254.169.254"], ["100.100.100.200"], ["::1"], ["fd00:ec2::254"],
                                       ["::ffff:10.0.0.1"], [PUBLIC_IP, "10.0.0.1"]])
def test_ssrf_via_dns_rejected_at_registration(ext, addresses):
    env = ext()
    env.net.dns[HOST] = addresses
    r = register(env)
    assert r.status_code == 502 and r.json()["error"]["code"] == "endpoint_host_not_allowed"
    assert env.net.requests == []


def test_dns_rebinding_blocked_at_run_time(ext):
    env = ext()
    register(env)                                   # registered while the name was public
    env.net.dns[HOST] = ["169.254.169.254"]         # attacker re-points DNS to cloud metadata
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "endpoint_host_not_allowed"
    env.net.dns[HOST] = [PUBLIC_IP, "127.0.0.1"]    # mixed answer
    assert run(env, business_token("biz-1")).status_code == 502
    env.net.dns.pop(HOST)                           # NXDOMAIN
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "endpoint_unresolvable"
    assert env.net.requests == []                   # nothing was ever sent


def test_redirects_are_not_followed(ext):
    env = ext()
    register(env)
    env.net.handler = lambda r: httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_redirect_blocked"
    assert len(env.net.requests) == 1 and env.net.requests[0].url.host == PUBLIC_IP


def test_host_allowlist(ext):
    env = ext(external_agent_allowed_host_suffixes="trusted-agents.kz")
    assert register(env).status_code == 422
    env.net.dns["fin.trusted-agents.kz"] = [PUBLIC_IP]
    assert register(env, endpoint_url="https://fin.trusted-agents.kz/run", health_url=None).status_code == 201


# ── 20. Logging ──────────────────────────────────────────────────────────────
def test_external_runs_are_logged_without_secrets(ext, caplog):
    from pathlib import Path

    from app.database.models import AgentRun, ExternalAgent

    env = ext()
    secret = register(env).json()["issued_secret"]
    env.net.handler = lambda r: httpx.Response(200, headers={"X-Request-ID": "dev-req-7"}, json={"response": "ok"})
    marker = "КОНФИДЕНЦИАЛЬНЫЙ-ЗАПРОС-31337"
    body = env.client.post("/agents/fin-docs/run", headers=business_token("biz-1"), json={"message": marker}).json()
    with env.db() as db:
        row = db.get(AgentRun, body["run_id"])
        stored = db.query(ExternalAgent).filter_by(slug="fin-docs").one()
    assert row.agent_type == "external_http" and row.external_agent_id == stored.id
    assert row.external_request_id == "dev-req-7" and row.status == "success" and row.llm_mode == "none"
    assert stored.auth_secret_encrypted and secret not in stored.auth_secret_encrypted   # encrypted at rest
    if env.settings.database_url.startswith("sqlite"):   # raw-file check is only possible for SQLite
        db_bytes = Path(env.settings.database_url.split("///", 1)[1]).read_bytes()
        wal = Path(env.settings.database_url.split("///", 1)[1] + "-wal")
        db_bytes += wal.read_bytes() if wal.exists() else b""
        assert secret.encode() not in db_bytes and marker.encode() not in db_bytes
    assert secret not in caplog.text and marker not in caplog.text
    record = env.client.get(f"/runs/{body['run_id']}", headers=business_token("biz-1")).json()
    B2RunMetadata.model_validate(record)
    assert record["agent_type"] == "external_http" and record["external_request_id"] == "dev-req-7"


def test_malicious_external_request_id_is_not_stored(ext):
    from app.database.models import AgentRun

    env = ext()
    register(env)
    env.net.handler = lambda r: httpx.Response(200, json={"response": "ok", "request_id": "x\n<script>" * 20})
    body = run(env, business_token("biz-1")).json()
    with env.db() as db:
        assert db.get(AgentRun, body["run_id"]).external_request_id is None


# ── 21. Limits ───────────────────────────────────────────────────────────────
def test_rate_limits_apply_to_external_agents(ext):
    env = ext(daily_run_limit_per_user=2)
    register(env)
    assert run(env, business_token("biz-1")).status_code == 200
    assert run(env, business_token("biz-1")).status_code == 200
    r = run(env, business_token("biz-1"))
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit_exceeded"
    assert len(env.net.requests) == 2


def test_concurrency_limit_returns_busy(ext):
    from app.database.models import ExternalAgent

    env = ext()
    register(env, max_concurrency=1)
    with env.db() as db:
        agent_id = db.query(ExternalAgent).filter_by(slug="fin-docs").one().id
    sem = env.client.app.state.external_client._agent_semaphore(agent_id, 1)
    assert sem.acquire(blocking=False)               # simulate one call in flight
    try:
        r = run(env, business_token("biz-1"))
    finally:
        sem.release()
    assert r.status_code == 429 and r.json()["error"]["code"] == "external_agent_busy"
    assert env.net.requests == []


# ── Registry operations ──────────────────────────────────────────────────────
def test_get_list_rotate_and_health(ext):
    env = ext()
    first = register(env).json()["issued_secret"]
    view = env.client.get("/registry/external-agents/fin-docs", headers=registry_token(scope="registry:read"))
    assert view.status_code == 200 and view.json()["agent"]["slug"] == "fin-docs"
    assert "kms_" not in view.text
    listing = env.client.get("/registry/external-agents", headers=registry_token(scope="registry:read")).json()
    assert [a["slug"] for a in listing["agents"]] == ["fin-docs"]
    rotated = env.client.post("/registry/external-agents/fin-docs/rotate-secret", headers=registry_token()).json()
    assert rotated["issued_secret"] and rotated["issued_secret"] != first
    env.net.handler = lambda r: (httpx.Response(200, json={"status": "ok"}) if r.method == "GET"
                                 else httpx.Response(200, json={"response": "ok"}))
    health = env.client.post("/registry/external-agents/fin-docs/health-check", headers=registry_token()).json()
    assert health["ok"] is True and health["status"] == "ok"
    assert env.net.requests[-1].method == "GET" and verify(rotated["issued_secret"], env.net.requests[-1])
    env.net.handler = lambda r: httpx.Response(503)
    health = env.client.post("/registry/external-agents/fin-docs/health-check", headers=registry_token()).json()
    assert health["ok"] is False
    assert env.client.get("/registry/external-agents/fin-docs", headers=registry_token()).json()["agent"][
        "last_health_status"] == health["status"]


def test_bearer_auth_method(ext):
    env = ext()
    token = "dev-bearer-token-not-real-0123456789"
    r = register(env, auth_method="bearer", auth_secret=token)
    assert r.status_code == 201 and r.json()["issued_secret"] is None
    seen = {}
    env.net.handler = lambda req: (seen.setdefault("auth", req.headers.get("authorization")),
                                   httpx.Response(200, json={"response": "ok"}))[1]
    assert run(env, business_token("biz-1")).status_code == 200
    assert seen["auth"] == f"Bearer {token}"
    assert token not in env.client.get("/registry/external-agents/fin-docs", headers=registry_token()).text


# ── 22–25. Backend 2 flow and built-in agents ────────────────────────────────
def _bridge(asgi_client):
    """Forward the engine's outbound request to an in-process ASGI app (the developer's server)."""
    def handler(request: httpx.Request) -> httpx.Response:
        path = urlsplit(str(request.url)).path
        r = asgi_client.request(request.method, path, content=request.content,
                                headers={k: v for k, v in request.headers.items() if k != "host"})
        return httpx.Response(r.status_code, headers={"X-Request-ID": r.headers.get("x-request-id", "")},
                              content=r.content)
    return handler


def test_full_marketplace_scenario_with_example_agent(ext):
    """Synthetic end-to-end flow (Backend 2 steps simulated with its real token formats)."""
    from fastapi.testclient import TestClient

    from examples.third_party_agent import agent_app

    env = ext()
    # Steps 1-4 (Backend 2): developer submits, admin approves; Backend 2 registers the approved agent.
    created = register(env, slug="fin-docs-assistant")
    assert created.status_code == 201
    agent_app.os.environ["KEME_AGENT_SECRET"] = created.json()["issued_secret"]  # developer installs the secret
    try:
        env.net.handler = _bridge(TestClient(agent_app.app))
        # Step 5: Backend 2 verifies metadata with its catalog token before publishing the card.
        catalog = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://keme-ai.onrender.com/moderation"))
        meta = env.client.get("/agents/fin-docs-assistant", headers=business_token(catalog, catalog, role="member"))
        assert meta.status_code == 200 and meta.json()["slug"] == "fin-docs-assistant"
        # Health check through the SSRF-safe client.
        health = env.client.post("/registry/external-agents/fin-docs-assistant/health-check",
                                 headers=registry_token()).json()
        assert health["ok"] is True
        # Steps 6-10: the business client runs the agent (Backend 2 signs a business token).
        business = business_token(str(uuid.uuid4()), str(uuid.uuid4()), role="admin")
        r = env.client.post("/agents/fin-docs-assistant/run", headers=business,
                            json={"message": "Счёт №7 от 01.11.2026 на 120 000 ₸ и акт на 30 000 ₸", "language": "ru"})
        assert r.status_code == 200, r.text
        body = r.json()
        B2Execution.model_validate(body)
        assert body["status"] == "success" and "150 000 ₸" in body["response"]
        assert body["data"]["total_kzt"] == 150000 and body["data"]["dates"] == ["01.11.2026"]
        # Step 11: the run is logged; Backend 2 can fetch the metadata for its own agent_runs row.
        record = env.client.get(f"/runs/{body['run_id']}", headers=business).json()
        B2RunMetadata.model_validate(record)
        assert record["agent_type"] == "external_http" and record["external_request_id"].startswith("fin-")
        # Escalation path: no amounts found.
        r = env.client.post("/agents/fin-docs-assistant/run", headers=business, json={"message": "Привет", "language": "ru"})
        assert r.json()["status"] == "escalation_required"
    finally:
        agent_app.os.environ.pop("KEME_AGENT_SECRET", None)


def test_builtin_agents_still_work_next_to_external(ext):
    env = ext(llm=ScriptedLLM(["## План"]))
    register(env)
    h = business_token("biz-1")
    slugs = [a["slug"] for a in env.client.get("/agents", headers=h).json()["agents"]]
    assert slugs[:3] == ["marketing", "support", "hr"] and "fin-docs" in slugs
    m = env.client.post("/agents/marketing/run", headers=h, json={"message": "Контент-план для кофейни"}).json()
    assert m["status"] == "success" and m["agent_type"] == "builtin" and m["mode"] == "openai"
    s = env.client.post("/agents/support/run", headers=h, json={"message": "Сколько стоит доставка?"}).json()
    assert s["status"] == "escalation_required" and s["agent_type"] == "builtin"
    hr = env.client.post("/agents/hr/run", headers=h, json={"message": "Ранжируй кандидатов"}).json()
    assert hr["status"] == "blocked" and hr["agent_type"] == "builtin"
    assert env.net.requests == []


def test_health_reports_external_agent_support(ext):
    env = ext()
    register(env)
    health = env.client.get("/health").json()
    assert health["external_agents"] == {"enabled": True, "registry_configured": True,
                                         "secrets_key_configured": True, "approved_count": 1}
    assert health["database_backend"] in ("sqlite", "postgresql")
    assert REGISTRY_SECRET not in json.dumps(health)


def test_external_agents_can_be_switched_off(ext):
    env = ext(external_agents_enabled=False)
    register(env)
    assert run(env, business_token("biz-1")).status_code == 404
    assert env.client.get("/agents/fin-docs", headers=business_token("biz-1")).status_code == 404


@pytest.mark.parametrize("secret", ["too-short-registry-secret", ENGINE_SECRET])
def test_weak_or_reused_registry_secret_disables_registry(ext, secret):
    env = ext(registry_jwt_secret=secret)
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(secret=secret), json=config())
    assert r.status_code == 503 and r.json()["error"]["code"] == "registry_not_configured"
    assert env.client.get("/health").json()["external_agents"]["registry_configured"] is False


def test_secrets_key_may_be_a_long_random_string(ext):
    """Operators on a phone can paste any random value of >= 32 characters instead of a Fernet key."""
    env = ext(external_agent_secrets_key="pasted-from-a-password-manager-0123456789ABCDEFGH")
    env.net.handler = lambda request: httpx.Response(200, json={"response": "ok"})
    assert register(env).status_code == 201
    assert run(env, business_token("biz-1")).json()["status"] == "success"
    assert env.client.get("/health").json()["external_agents"]["secrets_key_configured"] is True


def test_short_secrets_key_is_reported_not_crashing(ext):
    env = ext(external_agent_secrets_key="short")
    assert env.client.get("/health").json()["external_agents"]["secrets_key_configured"] is False
    r = env.client.put("/registry/external-agents/fin-docs", headers=registry_token(), json=config())
    assert r.status_code == 503 and r.json()["error"]["code"] == "registry_not_configured"


# ── regressions from the security review ─────────────────────────────────────
def test_compressed_responses_are_refused_without_decompressing(ext):
    """A tiny gzip 'bomb' must never be inflated: we ask for identity and refuse any encoding."""
    import gzip

    env = ext()
    register(env)
    bomb = gzip.compress(gzip.compress(b"\0" * (64 * 1024 * 1024)))           # 64 MiB of zeros, a few KB

    async def body():
        yield bomb
    env.net.handler = lambda r: httpx.Response(200, headers={"Content-Encoding": "gzip, gzip"}, content=body())
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_invalid_response"
    assert env.net.requests[-1].headers["accept-encoding"] == "identity"


def test_total_deadline_covers_slow_headers(ext):
    """A server that never finishes its headers is cut at the agent timeout, not per-read."""
    import asyncio

    env = ext()
    register(env, timeout_seconds=1)

    async def stall(request):
        await asyncio.sleep(30)
        return httpx.Response(200, json={"response": "late"})
    env.net.handler = stall
    started = time.monotonic()
    r = run(env, business_token("biz-1"))
    assert r.status_code == 504 and r.json()["error"]["code"] == "external_agent_timeout"
    assert time.monotonic() - started < 5


def test_total_deadline_covers_dripping_body(ext):
    import asyncio

    env = ext()
    register(env, timeout_seconds=1)

    async def drip():
        yield b'{"response": "'
        for _ in range(100):
            await asyncio.sleep(0.2)                 # each chunk arrives well within a per-read timeout
            yield b"a"
    env.net.handler = lambda r: httpx.Response(200, content=drip())
    started = time.monotonic()
    r = run(env, business_token("biz-1"))
    assert r.status_code == 504 and time.monotonic() - started < 5


def test_deeply_nested_json_is_an_invalid_response_not_a_crash(ext):
    env = ext()
    register(env)
    nested = b'{"response": "ok", "data": {"x": ' + b"[" * 100_000 + b"]" * 100_000 + b"}}"
    env.net.handler = lambda r: httpx.Response(200, content=nested)
    r = run(env, business_token("biz-1"))
    assert r.status_code == 502 and r.json()["error"]["code"] == "external_agent_invalid_response"


@pytest.mark.parametrize("field", ["is_active", "auth_method", "approval_status", "name", "visibility",
                                   "timeout_seconds", "supported_languages"])
def test_patch_rejects_null_for_required_fields(ext, field):
    env = ext()
    register(env)
    r = env.client.patch("/registry/external-agents/fin-docs", headers=registry_token(), json={field: None})
    assert r.status_code == 422
    agent = env.client.get("/registry/external-agents/fin-docs", headers=registry_token()).json()["agent"]
    assert agent["is_active"] is True and agent["revision"] == 1
    r = env.client.patch("/registry/external-agents/fin-docs", headers=registry_token(), json={"health_url": None})
    assert r.status_code == 200 and r.json()["agent"]["health_url"] is None


@pytest.mark.parametrize("address", ["fec0::1", "64:ff9b:1::5db8:d822"])
def test_site_local_and_local_nat64_are_not_public(address):
    from app.services.ssrf import is_public_address

    assert is_public_address(address) is False
    assert is_public_address("64:ff9b::5db8:d822") is True          # well-known NAT64 of a public IPv4


def test_fullwidth_dot_ip_literals_are_refused(ext):
    env = ext()
    r = register(env, endpoint_url="https://93。84。216。34/run", health_url=None)
    assert r.status_code == 422 and r.json()["error"]["code"] == "endpoint_host_not_allowed"


def test_one_agent_cannot_take_every_engine_slot(ext):
    env = ext(external_agent_max_concurrency=4)
    client = env.client.app.state.external_client
    assert client._agent_semaphore("a", 50)._initial_value == 2
