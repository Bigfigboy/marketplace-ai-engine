"""Smoke test of a deployed AI Engine with a deployed third-party agent (manual, operator-run).

Registers the agent as a PRIVATE (restricted) agent visible only to a fictional test company, so
it never appears in the marketplace catalog, checks health, runs one request and disables it.

Secrets come from environment variables and are never printed (except the agent's HMAC secret,
which the engine issues once and you must copy to the agent's server):

    REGISTRY_JWT_SECRET   same value as on the AI Engine
    JWT_SECRET            same value as on the AI Engine (= Backend 2 ENGINE_JWT_SECRET)
    JWT_AUDIENCE          default ai-engine
    JWT_ISSUER            default marketplace-backend

Usage:
    python scripts/external_agent_smoke_test.py --engine https://ai-engine-demo.onrender.com \
        --endpoint https://<agent>.onrender.com/keme/run --health https://<agent>.onrender.com/health

Only the URLs you pass are contacted. Nothing is retried automatically.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import httpx
import jwt

TEST_COMPANY = "smoke-test-company-fictional"


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        sys.exit(f"Set the {name} environment variable first.")
    return value


def registry_headers() -> dict[str, str]:
    now = int(time.time())
    claims = {"sub": "smoke-test-operator", "scope": "registry:read registry:write", "aud": "ai-engine-registry",
              "iss": _env("JWT_ISSUER", "marketplace-backend"), "iat": now, "exp": now + 300}
    return {"Authorization": "Bearer " + jwt.encode(claims, _env("REGISTRY_JWT_SECRET"), algorithm="HS256")}


def business_headers() -> dict[str, str]:
    now = int(time.time())
    claims = {"sub": "smoke-test-user", "company_id": TEST_COMPANY, "company_name": "Smoke test (fictional)",
              "role": "admin", "aud": _env("JWT_AUDIENCE", "ai-engine"), "iss": _env("JWT_ISSUER", "marketplace-backend"),
              "iat": now, "exp": now + 300}
    return {"Authorization": "Bearer " + jwt.encode(claims, _env("JWT_SECRET"), algorithm="HS256")}


def show(step: str, response: httpx.Response) -> dict:
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    error = body.get("error", {}) if isinstance(body, dict) else {}
    print(f"[{step}] HTTP {response.status_code}" + (f" {error.get('code')}: {error.get('message')}" if error else ""))
    return body if isinstance(body, dict) else {}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", required=True, help="AI Engine base URL")
    parser.add_argument("--endpoint", required=True, help="agent run endpoint (https)")
    parser.add_argument("--health", help="agent health endpoint (https, same host)")
    parser.add_argument("--slug", default="smoke-fin-docs")
    parser.add_argument("--keep", action="store_true", help="do not disable the agent at the end")
    args = parser.parse_args()
    engine = args.engine.rstrip("/")

    with httpx.Client(timeout=90) as http:
        print("[health]", http.get(f"{engine}/health").json().get("external_agents"))
        body = show("register", http.put(f"{engine}/registry/external-agents/{args.slug}", headers=registry_headers(), json={
            "name": "Smoke test: Financial Document Assistant (fictional)", "description": "Operator smoke test",
            "category": "finance", "version": "1.0.0", "developer_id": "smoke-test-developer",
            "backend_ref": "smoke-test", "endpoint_url": args.endpoint, "health_url": args.health,
            "auth_method": "hmac_sha256", "approval_status": "approved", "is_active": True,
            "visibility": "restricted", "supported_languages": ["ru", "kk", "en"], "timeout_seconds": 60}))
        if "agent" not in body:
            sys.exit(1)
        if body.get("issued_secret"):
            print("\nThe engine issued a NEW signing secret (shown once). Set it on the agent's server as")
            print("KEME_AGENT_SECRET, redeploy/restart the agent, then press Enter:\n")
            print("    " + body["issued_secret"] + "\n")
            input()
        show("grant", http.put(f"{engine}/registry/external-agents/{args.slug}/grants/{TEST_COMPANY}",
                               headers=registry_headers()))
        print("[health-check]", show("health-check", http.post(
            f"{engine}/registry/external-agents/{args.slug}/health-check", headers=registry_headers())))
        run = show("run", http.post(f"{engine}/agents/{args.slug}/run", headers=business_headers(), json={
            "message": "Счёт №7 от 01.11.2026 на 120 000 ₸ и акт на 30 000 ₸", "language": "ru"}))
        if run.get("run_id"):
            print(f"  status={run.get('status')} mode={run.get('mode')} agent_type={run.get('agent_type')}")
            print(f"  response={run.get('response', '')[:300]!r}")
            print(f"  data={run.get('data')}")
        if not args.keep:
            show("disable", http.post(f"{engine}/registry/external-agents/{args.slug}/disable", headers=registry_headers()))


if __name__ == "__main__":
    main()
