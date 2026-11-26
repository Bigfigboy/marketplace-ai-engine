# Пример стороннего агента: AI Financial Document Assistant (вымышленный)

Минимальный агент по стандарту [THIRD_PARTY_AGENT_STANDARD.md](../../docs/THIRD_PARTY_AGENT_STANDARD.md).
Платные LLM не нужны: «интеллект» — несколько строк анализа текста (суммы в тенге и даты), которые вы
заменяете своей моделью в функции `generate_answer` файла `agent_app.py`.

## Запуск локально

```bash
cd ai-engine/examples/third_party_agent
python -m venv .venv && source .venv/bin/activate     # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
KEME_AGENT_SECRET=kms_local_test_secret_0123456789abcdef uvicorn agent_app:app --port 9000
```

Windows PowerShell: `$env:KEME_AGENT_SECRET="kms_local_test_secret_0123456789abcdef"; uvicorn agent_app:app --port 9000`

Проверка (в другом терминале):

```bash
curl -s http://127.0.0.1:9000/health
python - <<'EOF'
import hashlib, hmac, json, time, urllib.request, uuid
secret, run_id = "kms_local_test_secret_0123456789abcdef", str(uuid.uuid4())
body = json.dumps({"api_version": "1", "run_id": run_id, "agent": "fin-docs", "language": "ru",
                   "message": "Счёт на 120 000 ₸ от 01.11.2026", "options": {}, "context": {}}).encode()
ts = str(int(time.time()))
sig = "v1=" + hmac.new(secret.encode(), f"{ts}.{run_id}.".encode() + body, hashlib.sha256).hexdigest()
req = urllib.request.Request("http://127.0.0.1:9000/keme/run", data=body, method="POST", headers={
    "Content-Type": "application/json", "X-Keme-Timestamp": ts, "X-Keme-Run-Id": run_id, "X-Keme-Signature": sig})
print(urllib.request.urlopen(req).read().decode())
EOF
```

Ожидаемо: `200` и JSON с `"total_kzt": 120000`; с неверной подписью — `401`.

## Подключение к Keme AI

Keme AI вызывает только **публичные HTTPS**-адреса: `http://127.0.0.1:9000` для платформы недоступен
специально (защита от SSRF). Для реального подключения разверните агент на любом HTTPS-хостинге
(например, отдельным Web Service на Render с этой папкой и командой
`uvicorn agent_app:app --host 0.0.0.0 --port $PORT`), задайте там `KEME_AGENT_SECRET` из Keme AI и
укажите в заявке:

- run endpoint: `https://<ваш-домен>/keme/run`
- health endpoint: `https://<ваш-домен>/health`
- auth: `hmac_sha256`

Полный путь «агент ↔ движок» проверяется автотестом
`tests/test_external_agents.py::test_full_marketplace_scenario_with_example_agent` (агент запускается
в том же процессе, сеть имитируется).

## Что адаптировать

- `generate_answer()` — ваша модель / логика; верните `response`, при необходимости `status`, `data`, `usage`.
- Хранилище идемпотентности `_seen_runs` — в памяти процесса; в продакшене используйте БД/Redis.
- Не логируйте `message` и заголовки подписи.
