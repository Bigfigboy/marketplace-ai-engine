"""Example third-party agent for Keme AI: "AI Financial Document Assistant" (fictional).

A minimal, self-contained FastAPI service implementing the Keme AI external agent standard
(docs/THIRD_PARTY_AGENT_STANDARD.md). It needs no paid LLM: the "intelligence" is a few lines of
deterministic text analysis that you replace with your own model in ``generate_answer``.

Run locally:
    pip install -r requirements.txt
    KEME_AGENT_SECRET=<secret issued by Keme AI> uvicorn agent_app:app --port 9000

Endpoints:
    POST /keme/run   the run endpoint you register with Keme AI (HTTPS in production)
    GET  /health     the optional health endpoint
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from collections import OrderedDict
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

MAX_SKEW_SECONDS = 300          # reject requests older/newer than 5 minutes (replay protection)
MAX_BODY_BYTES = 64 * 1024
app = FastAPI(title="Fictional Financial Document Assistant", docs_url=None, redoc_url=None)
_seen_runs: OrderedDict[str, dict[str, Any]] = OrderedDict()   # run_id -> answer (idempotency)


def _secret() -> str:
    secret = os.environ.get("KEME_AGENT_SECRET", "")
    if len(secret) < 16:
        raise RuntimeError("Set KEME_AGENT_SECRET to the secret issued by Keme AI")
    return secret


def verify_signature(secret: str, timestamp: str, run_id: str, body: bytes, signature: str) -> bool:
    """Keme AI signs "<timestamp>.<run_id>." + raw body with HMAC-SHA256: header "v1=<hex>"."""
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > MAX_SKEW_SECONDS:
        return False
    expected = "v1=" + hmac.new(secret.encode(), f"{timestamp}.{run_id}.".encode() + body,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def generate_answer(message: str, language: str, options: dict[str, Any]) -> dict[str, Any]:
    """Replace this function with your own model or business logic."""
    amounts = [float(a.replace(" ", "").replace(",", ".")) for a in
               re.findall(r"(\d[\d ]*(?:[.,]\d+)?)\s*(?:₸|тг|тенге|KZT)", message, flags=re.IGNORECASE)]
    dates = re.findall(r"\b\d{2}\.\d{2}\.\d{4}\b", message)
    total = sum(amounts)
    total_text = f"{total:,.0f}".replace(",", " ")
    if language == "en":
        text = (f"Found {len(amounts)} amount(s) in tenge, total {total_text} KZT; dates: {', '.join(dates) or 'none'}. "
                "This is an automated draft, verify it with an accountant.")
    elif language == "kk":
        text = (f"Теңгедегі {len(amounts)} сома табылды, барлығы {total_text} ₸; күндер: {', '.join(dates) or 'жоқ'}. "
                "Бұл автоматты жоба, бухгалтермен тексеріңіз.")
    else:
        text = (f"Найдено сумм в тенге: {len(amounts)}, итого {total_text} ₸; даты: {', '.join(dates) or 'нет'}. "
                "Это автоматический черновик, проверьте его с бухгалтером.")
    status = "success" if amounts else "escalation_required"
    return {"response": text, "status": status,
            "data": {"amounts_kzt": amounts, "total_kzt": total, "dates": dates},
            "usage": {"input_tokens": 0, "output_tokens": 0}}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/keme/run")
async def run(request: Request,
              x_keme_timestamp: str = Header(default=""), x_keme_signature: str = Header(default=""),
              x_keme_run_id: str = Header(default="")) -> JSONResponse:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    if not verify_signature(_secret(), x_keme_timestamp, x_keme_run_id, body, x_keme_signature):
        raise HTTPException(status_code=401, detail="invalid signature")
    payload = await request.json()
    run_id = payload.get("run_id", "")
    if run_id != x_keme_run_id:
        raise HTTPException(status_code=400, detail="run id mismatch")
    if run_id in _seen_runs:                       # duplicate delivery: return the same answer
        return JSONResponse(_seen_runs[run_id])
    answer = generate_answer(str(payload.get("message", ""))[:20_000], payload.get("language", "ru"),
                             payload.get("options") or {})
    answer["request_id"] = f"fin-{run_id[:8]}"
    _seen_runs[run_id] = answer
    while len(_seen_runs) > 1000:
        _seen_runs.popitem(last=False)
    # Never log the message, the secret or the signature.
    return JSONResponse(answer, headers={"X-Request-ID": answer["request_id"]})
