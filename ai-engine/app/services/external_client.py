"""HTTP client for third-party (``external_http``) agents.

Guarantees for every call:
* SSRF checks + DNS validation on each call and IP pinning (see ``app.services.ssrf``);
* HTTPS only, no redirects, no proxies from the environment, a fresh connection per call
  (pooled connections are keyed by IP and must not be shared between host names);
* request size limit, streamed response with a hard size limit counted on the raw bytes
  (``Accept-Encoding: identity``; compressed responses are refused, so no decompression bombs);
* connect/read timeouts AND one hard deadline for the whole exchange (connect, TLS, headers,
  body), so a server dripping bytes cannot hold a slot past the agent's timeout;
* per-agent and engine-wide concurrency limits (no queueing: a busy agent returns 429);
* no automatic retries (agent calls are not idempotent; ``X-Keme-Run-Id`` lets the developer
  de-duplicate);
* errors never reveal the URL, resolved addresses, credentials or the raw third-party body.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.core.config import Settings
from app.core.errors import AppError
from app.services.agent_secrets import sign
from app.services.ssrf import Resolver, ValidatedEndpoint, system_resolver, validate_endpoint

logger = logging.getLogger("app.external")

USER_AGENT = "KemeAI-Engine/1.0 (+external_http)"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ExternalAgentError(AppError):
    status_code = 502
    code = "external_agent_error"


async def _single(content: bytes):
    yield content


def _timeout() -> ExternalAgentError:
    return ExternalAgentError("The third-party agent did not answer in time.", code="external_agent_timeout",
                              status_code=504)


def _too_large() -> ExternalAgentError:
    return ExternalAgentError("The third-party agent response is too large.", code="external_agent_response_too_large")


def _invalid() -> ExternalAgentError:
    return ExternalAgentError("The third-party agent returned an invalid response.",
                              code="external_agent_invalid_response")


class ExternalUsage(BaseModel):
    input_tokens: int = Field(default=0, ge=0, le=10_000_000)
    output_tokens: int = Field(default=0, ge=0, le=10_000_000)


class ExternalResponse(BaseModel):
    """What a third-party agent must return (see docs/THIRD_PARTY_AGENT_STANDARD.md)."""

    response: str = Field(min_length=1, max_length=50_000)
    status: str = "success"
    data: dict[str, Any] | None = None
    usage: ExternalUsage = Field(default_factory=ExternalUsage)
    warnings: list[str] = Field(default_factory=list, max_length=10)
    request_id: str | None = None

    @field_validator("status")
    @classmethod
    def _status(cls, value: str) -> str:
        if value not in ("success", "escalation_required"):
            raise ValueError("status must be success or escalation_required")
        return value

    @field_validator("warnings")
    @classmethod
    def _warnings(cls, value: list[str]) -> list[str]:
        return [str(w)[:100] for w in value]


@dataclass
class CallResult:
    response: ExternalResponse
    external_request_id: str | None
    duration_ms: int


@dataclass
class ExternalCallTarget:
    agent_id: str
    slug: str
    endpoint_url: str
    auth_method: str
    secret: str
    timeout_seconds: float
    max_concurrency: int
    extra_headers: dict[str, str] = field(default_factory=dict)


class ExternalAgentClient:
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None,
                 resolver: Resolver = system_resolver) -> None:
        self.settings = settings
        self.transport = transport          # tests inject a MockTransport; production uses the default
        self.resolver = resolver
        self._global = threading.BoundedSemaphore(settings.external_agent_max_concurrency)
        self._per_agent: dict[str, tuple[int, threading.BoundedSemaphore]] = {}
        self._lock = threading.Lock()

    # ── concurrency ──────────────────────────────────────────────────────────
    def _agent_semaphore(self, agent_id: str, size: int) -> threading.BoundedSemaphore:
        # One agent may never take every engine-wide slot (at most half of them).
        size = max(1, min(size, self.settings.external_agent_max_concurrency // 2 or 1))
        with self._lock:
            current = self._per_agent.get(agent_id)
            if current is None or current[0] != size:
                current = (size, threading.BoundedSemaphore(size))
                self._per_agent[agent_id] = current
            return current[1]

    # ── public API ───────────────────────────────────────────────────────────
    def validate(self, url: str) -> ValidatedEndpoint:
        return validate_endpoint(url, allowed_ports=self.settings.external_allowed_ports,
                                 allowed_suffixes=self.settings.external_allowed_host_suffixes,
                                 resolver=self.resolver)

    def call(self, target: ExternalCallTarget, payload: dict[str, Any], *, run_id: str, deadline: float) -> CallResult:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > self.settings.external_agent_max_request_bytes:
            raise AppError("The request is too large for third-party agents.", code="external_agent_request_too_large",
                           status_code=413)
        with self._slots(target):
            return self._call(target, body, run_id=run_id, deadline=deadline, method="POST")

    @contextmanager
    def _slots(self, target: ExternalCallTarget) -> Iterator[None]:
        """Per-agent + engine-wide slots; no queueing (busy -> 429)."""
        agent_sem = self._agent_semaphore(target.agent_id, target.max_concurrency)
        if not agent_sem.acquire(blocking=False):
            raise AppError("The agent is busy, retry shortly.", code="external_agent_busy", status_code=429,
                           headers={"Retry-After": "2"})
        try:
            if not self._global.acquire(blocking=False):
                raise AppError("Too many third-party agent calls in progress, retry shortly.",
                               code="external_agent_busy", status_code=429, headers={"Retry-After": "2"})
            try:
                yield
            finally:
                self._global.release()
        finally:
            agent_sem.release()

    def health(self, target: ExternalCallTarget, health_url: str) -> tuple[bool, str]:
        """GET the health URL. Returns (ok, short status) and never raises for network errors."""
        try:
            with self._slots(target):
                result = self._raw(target, b"", run_id="health",
                                   deadline=time.monotonic() + min(10.0, target.timeout_seconds),
                                   method="GET", url=health_url)
        except AppError as exc:
            return False, exc.code
        status, payload = result
        if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
            return False, f"unhealthy_http_{status}" if status != 200 else "unhealthy_response"
        return True, "ok"

    # ── internals ────────────────────────────────────────────────────────────
    def _headers(self, target: ExternalCallTarget, endpoint: ValidatedEndpoint, body: bytes, run_id: str) -> dict[str, str]:
        timestamp = str(int(time.time()))
        headers = {
            "Host": endpoint.host if endpoint.port == 443 else f"{endpoint.host}:{endpoint.port}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "X-Keme-Agent": target.slug,
            "X-Keme-Run-Id": run_id,
            "X-Keme-Timestamp": timestamp,
        }
        if body:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if target.auth_method == "hmac_sha256":
            headers["X-Keme-Signature"] = sign(target.secret, timestamp, run_id, body)
        elif target.auth_method == "bearer":
            headers["Authorization"] = f"Bearer {target.secret}"
        return headers

    def _raw(self, target: ExternalCallTarget, body: bytes, *, run_id: str, deadline: float, method: str,
             url: str | None = None) -> tuple[int, Any]:
        endpoint = self.validate(url or target.endpoint_url)          # re-resolved on every call
        # Hard budget: the agent's own timeout, never beyond the run's overall deadline.
        remaining = min(deadline - time.monotonic(), target.timeout_seconds)
        if remaining < 0.5:
            raise _timeout()
        started = time.monotonic()
        # The whole exchange (connect, TLS, headers, body) runs under ONE hard deadline: per-read
        # socket timeouts alone let a server drip bytes forever and pin our concurrency slots.
        try:
            status, raw, retry_after, external_id = asyncio.run(asyncio.wait_for(
                self._exchange(target, endpoint, body, run_id=run_id, method=method, remaining=remaining),
                timeout=remaining))
        except TimeoutError:
            raise _timeout() from None
        logger.info("external_agent_http", extra={"agent": target.slug, "status": status,
                                                  "duration_ms": int((time.monotonic() - started) * 1000)})
        if status in (401, 403):
            raise ExternalAgentError("The third-party agent rejected the engine's credentials.",
                                     code="external_agent_auth_failed")
        if status == 429:
            headers = {"Retry-After": retry_after} if retry_after.isdigit() and int(retry_after) <= 3600 else None
            raise ExternalAgentError("The third-party agent is rate limiting requests.",
                                     code="external_agent_rate_limited", status_code=429, headers=headers)
        if status >= 500 or (status >= 400 and method == "POST"):
            raise ExternalAgentError("The third-party agent returned an error.", code="external_agent_unavailable"
                                     if status >= 500 else "external_agent_rejected_request")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, ValueError, RecursionError):      # incl. JSONDecodeError, deep nesting
            raise _invalid() from None
        if method == "POST":
            payload = {"__body": payload, "__request_id": external_id}
        return status, payload

    async def _exchange(self, target: ExternalCallTarget, endpoint: ValidatedEndpoint, body: bytes, *, run_id: str,
                        method: str, remaining: float) -> tuple[int, bytes, str, str]:
        address = endpoint.addresses[0]
        literal = f"[{address}]" if ":" in address else address
        pinned_url = f"https://{literal}:{endpoint.port}{endpoint.path_query}"
        read_timeout = min(target.timeout_seconds, remaining)
        timeout = httpx.Timeout(connect=min(self.settings.external_agent_connect_timeout_seconds, read_timeout),
                                read=read_timeout, write=read_timeout, pool=1.0)
        limit = self.settings.external_agent_max_response_bytes
        try:
            async with httpx.AsyncClient(transport=self.transport, follow_redirects=False, trust_env=False,
                                         timeout=timeout, max_redirects=0) as client:
                async with client.stream(method, pinned_url, content=body or None,
                                         headers=self._headers(target, endpoint, body, run_id),
                                         extensions={"sni_hostname": endpoint.host}) as response:
                    status = response.status_code
                    if 300 <= status < 400:
                        raise ExternalAgentError("The third-party agent tried to redirect; redirects are not allowed.",
                                                 code="external_agent_redirect_blocked")
                    # We ask for identity encoding and never decompress: a few KB of gzip could
                    # otherwise expand to gigabytes before any size check runs.
                    encoding = response.headers.get("content-encoding", "").strip().lower()
                    if encoding not in ("", "identity"):
                        raise _invalid()
                    declared = response.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > limit:
                        raise _too_large()
                    chunks: list[bytes] = []
                    size = 0
                    if response.is_stream_consumed:     # in-memory responses (test transports) are pre-read
                        stream: Any = _single(response.content)
                    else:
                        stream = response.aiter_raw()
                    async for chunk in stream:
                        size += len(chunk)
                        if size > limit:
                            raise _too_large()
                        chunks.append(chunk)
                    return (status, b"".join(chunks), response.headers.get("retry-after", ""),
                            response.headers.get("x-request-id", ""))
        except httpx.TimeoutException:
            raise _timeout() from None
        except httpx.HTTPError:
            raise ExternalAgentError("The third-party agent is unavailable.", code="external_agent_unavailable") from None

    def _call(self, target: ExternalCallTarget, body: bytes, *, run_id: str, deadline: float, method: str) -> CallResult:
        started = time.monotonic()
        _, wrapped = self._raw(target, body, run_id=run_id, deadline=deadline, method=method)
        payload, header_id = wrapped["__body"], wrapped["__request_id"]
        if not isinstance(payload, dict):
            raise ExternalAgentError("The third-party agent returned an invalid response.",
                                     code="external_agent_invalid_response")
        try:
            parsed = ExternalResponse.model_validate(payload)
        except (ValidationError, RecursionError):
            raise ExternalAgentError("The third-party agent returned an invalid response.",
                                     code="external_agent_invalid_response") from None
        parsed.response = _CONTROL_RE.sub("", parsed.response)
        try:
            data_size = len(json.dumps(parsed.data, ensure_ascii=False)) if parsed.data is not None else 0
        except (ValueError, TypeError, RecursionError):
            raise _invalid() from None
        if data_size > 100_000:
            raise ExternalAgentError("The third-party agent response is too large.",
                                     code="external_agent_response_too_large")
        candidate = parsed.request_id or header_id or ""
        external_id = candidate if _REQUEST_ID_RE.match(candidate) else None
        return CallResult(response=parsed, external_request_id=external_id,
                          duration_ms=int((time.monotonic() - started) * 1000))
