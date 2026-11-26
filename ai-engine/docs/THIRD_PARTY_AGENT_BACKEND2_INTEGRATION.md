# Сторонние AI-агенты: интеграция Backend 2 ↔ AI Engine

Документ для разработчика Backend 2 (`Lipstickbot/marketplace-backend-2`). Изучать код AI Engine не нужно.
Состояние Backend 2 сверено с веткой `main` (коммит `e5c1529`): `engine_client.py`, `execution.py`,
`marketplace.py`, миграции `agent_integrations`, `activate_engine_agents_on_review`.

**Главная идея.** Сторонний агент — это HTTPS-сервис разработчика. После одобрения модератором Backend 2
регистрирует его в AI Engine под **engine slug**. Дальше всё работает через уже существующий у вас путь:
`GET /agents/{engine_slug}` при одобрении (карточка каталога) и `POST /agents/{engine_slug}/run` при
запуске. Ваш код исполнения (`execution.py`) и модели ответа (`Execution`, `EngineRunMetadata`) менять
**не нужно** — это проверено на ваших настоящих pydantic-моделях.

Что нужно добавить у вас — §10 (секрет реестра, вызовы реестра при модерации, поля заявки).

## 1. Кто за что отвечает

| Backend 2 (источник истины) | AI Engine |
|---|---|
| заявки, модерация, решение «одобрен/отклонён», публикация карточки, каталог | хранит техническую конфигурацию одобренного агента и **зеркало** решения модерации |
| `connect_requests`, права компаний, подписки | повторно проверяет: агент одобрен, активен, видим компании |
| показывает разработчику HMAC-секрет (один раз) | генерирует и хранит секрет **зашифрованным**, подписывает запросы |
| своя `agent_runs` (история для UI) | технический журнал запусков, вызов HTTPS-агента, SSRF-защита, лимиты, таймауты |

AI Engine **никогда сам не одобряет и не публикует** агента: запуск возможен только после того, как
Backend 2 передал `approval_status: "approved"`. Две системы модерации не конкурируют: решение
принимает Backend 2, движок лишь отказывается запускать то, что не одобрено.

## 2. Endpoints, которые вызывает Backend 2

| Метод и путь | Токен | Назначение |
|---|---|---|
| `PUT /registry/external-agents/{slug}` | реестр (`registry:write`) | зарегистрировать или полностью заменить конфигурацию (идемпотентно) |
| `PATCH /registry/external-agents/{slug}` | реестр (`registry:write`) | частичное изменение |
| `GET /registry/external-agents/{slug}` | реестр (`registry:read`) | конфигурация и состояние (без секретов) |
| `GET /registry/external-agents` | реестр (`registry:read`) | список (для сверки) |
| `POST /registry/external-agents/{slug}/disable` | реестр (`registry:write`) | отключить (запуски сразу запрещены) |
| `POST /registry/external-agents/{slug}/enable` | реестр (`registry:write`) | снова включить (только одобренного) |
| `POST /registry/external-agents/{slug}/health-check` | реестр (`registry:write`) | проверить доступность агента |
| `POST /registry/external-agents/{slug}/rotate-secret` | реестр (`registry:write`) | выдать новый HMAC-секрет (показывается один раз) |
| `GET /registry/external-agents/{slug}/grants` | реестр (`registry:read`) | компании с доступом к приватному агенту |
| `PUT` / `DELETE /registry/external-agents/{slug}/grants/{company_id}` | реестр (`registry:write`) | выдать / отозвать доступ компании |
| `GET /agents`, `GET /agents/{slug}` | бизнес (как сейчас) | метаданные; сторонний агент виден только одобренным и активным |
| `POST /agents/{slug}/run` | бизнес (как сейчас) | запуск встроенного **или** стороннего агента |
| `GET /runs/{run_id}` | бизнес (как сейчас) | метаданные запуска для вашей `agent_runs` |
| `GET /health` | без токена | в т.ч. `external_agents.registry_configured`, `approved_count` |

Публичного endpoint «зарегистрируй URL и сразу запусти» нет. Бизнес-токены, токены разработчиков и
каталожный токен на `/registry/*` получают `401`.

## 3. Аутентификация

### 3.1 Бизнес-токен (без изменений)

Тот же, что вы уже выпускаете в `EngineClient._sign`: HS256, секрет `ENGINE_JWT_SECRET` (в движке —
`JWT_SECRET`), claims `sub`, `company_id`, `role`, `company_name`, `aud=ai-engine`,
`iss=marketplace-backend`, `iat`, `exp` (+300 с). Менять ничего не нужно.

### 3.2 Токен реестра (новый)

Отдельный секрет, чтобы утечка или ошибка в выпуске бизнес-токенов не давала права регистрировать URL.

| Параметр | Значение |
|---|---|
| Секрет | **новый** `ENGINE_REGISTRY_JWT_SECRET` у вас = `REGISTRY_JWT_SECRET` в движке (≥ 32 байт, не равен `ENGINE_JWT_SECRET` и секретам Supabase) |
| Алгоритм | HS256 |
| `aud` | `ai-engine-registry` |
| `iss` | `marketplace-backend` |
| `sub` | id модератора (`profiles.id`) или имя сервиса, например `backend2-sync` — попадает в аудит (`updated_by`) |
| `scope` | `"registry:read registry:write"` (только чтение — `"registry:read"`) |
| `iat`, `exp` | обязательны; `exp - iat` ≤ 900 с (рекомендуется 300) |

```python
import time, jwt

def registry_token(actor_id: str, write: bool = True) -> str:
    now = int(time.time())
    return jwt.encode({"sub": actor_id, "scope": "registry:read registry:write" if write else "registry:read",
                       "aud": "ai-engine-registry", "iss": "marketplace-backend", "iat": now, "exp": now + 300},
                      settings.engine_registry_jwt_secret.get_secret_value(), algorithm="HS256")
```

## 4. Регистрация одобренного агента

`PUT /registry/external-agents/{slug}` — slug: `^[a-z][a-z0-9-]{1,63}$`, не `marketing`/`support`/`hr`.
Рекомендуется тот же slug, что `engine_slug` карточки.

```http
PUT /registry/external-agents/fin-docs HTTP/1.1
Authorization: Bearer <registry token>
Content-Type: application/json

{
  "name": "AI Financial Document Assistant",
  "description": "Черновой разбор счетов и актов (вымышленный пример)",
  "category": "finance",
  "version": "1.0.0",
  "developer_id": "7b0f1d2e-0000-4000-8000-000000000001",
  "backend_ref": "submission:3c9e7a10-0000-4000-8000-000000000002",
  "endpoint_url": "https://fin-agent.example-developer.kz/keme/run",
  "health_url": "https://fin-agent.example-developer.kz/health",
  "auth_method": "hmac_sha256",
  "approval_status": "approved",
  "is_active": true,
  "visibility": "marketplace",
  "supported_languages": ["ru", "kk", "en"],
  "capabilities": ["invoice_totals"],
  "input_schema": {"type": "object", "properties": {}},
  "output_schema": {"type": "object", "properties": {"total_kzt": {"type": "number"}}},
  "accepts_history": false,
  "timeout_seconds": 30,
  "max_concurrency": 4
}
```

Ответ `201` (создан) или `200` (заменён):

```json
{
  "agent": {
    "id": "0e8c2f5a-...", "slug": "fin-docs", "agent_type": "external_http", "name": "AI Financial Document Assistant",
    "developer_id": "7b0f1d2e-...", "backend_ref": "submission:3c9e7a10-...",
    "endpoint_url": "https://fin-agent.example-developer.kz/keme/run",
    "health_url": "https://fin-agent.example-developer.kz/health",
    "auth_method": "hmac_sha256", "auth_secret_configured": true, "auth_secret_rotated_at": "2026-11-26T10:00:00Z",
    "approval_status": "approved", "is_active": true, "status": "approved", "visibility": "marketplace",
    "supported_languages": ["ru", "kk", "en"], "capabilities": ["invoice_totals"],
    "input_schema": {"...": "..."}, "output_schema": {"...": "..."}, "accepts_history": false,
    "timeout_seconds": 30.0, "max_concurrency": 4, "revision": 1,
    "last_health_status": null, "last_health_at": null, "created_by": "7b0f...", "updated_by": "7b0f...",
    "created_at": "...", "updated_at": "..."
  },
  "created": true,
  "issued_secret": "kms_1Xb...сохраните_и_передайте_разработчику"
}
```

Поля и правила:

| Поле | Правила |
|---|---|
| `endpoint_url`, `health_url` | только `https://`, порт 443, публичное DNS-имя (не IP), без логина в URL; `health_url` — тот же хост. Проверяются с DNS при регистрации и перед каждым вызовом |
| `auth_method` | `hmac_sha256` (движок генерирует секрет и возвращает в `issued_secret` **один раз**) или `bearer` (передайте токен разработчика в `auth_secret`) |
| `auth_secret` | только запись; никогда не возвращается |
| `approval_status` | `pending` / `approved` / `rejected` — **ваше** решение модерации |
| `is_active` | технический выключатель; итоговый `status`: `pending`, `approved`, `rejected`, `disabled` |
| `visibility` | `marketplace` (видят все компании, доступ решают ваши `connect_requests`) или `restricted` (только компании из grants) |
| `developer_id` | владелец; `PUT` с другим `developer_id` на существующий slug → `403 agent_owner_mismatch` |
| `expected_revision` | необязательно: защита от гонок, при несовпадении `409 revision_conflict` |
| `accepts_history` | `false` по умолчанию: история чата агенту не передаётся |
| `timeout_seconds` | 1–60 (больше — обрезается до `EXTERNAL_AGENT_MAX_TIMEOUT_SECONDS`) |

Ошибки регистрации: `422 invalid_endpoint` / `endpoint_https_required` / `endpoint_host_not_allowed` /
`endpoint_port_not_allowed` / `validation_error`, `502 endpoint_unresolvable` / `endpoint_host_not_allowed`
(DNS указывает на непубличный адрес), `409 slug_conflict` / `revision_conflict`, `403 agent_owner_mismatch`.

## 5. Изменение, отключение, повторная активация

```http
PATCH /registry/external-agents/fin-docs
{"description": "Новая версия описания", "version": "1.1.0", "expected_revision": 1}
```

- Смена `endpoint_url` без `approval_status` в том же запросе **сбрасывает** одобрение в `pending`
  (новый адрес — повторная модерация).
- Отключить: `POST /registry/external-agents/fin-docs/disable` (тело необязательно:
  `{"expected_revision": 2, "reason": "complaint"}`) → запуски сразу `403 agent_disabled`, агент исчезает
  из `GET /agents`.
- Включить: `POST .../enable` → только если `approval_status = approved`, иначе `409 agent_not_approved`.
- Отклонить после публикации: `PATCH {"approval_status": "rejected"}`.
- Новый HMAC-секрет: `POST .../rotate-secret` → `issued_secret` один раз (старый перестаёт работать сразу).
- Проверка доступности: `POST .../health-check` → `{"slug","ok","status","checked_at"}`; результат также
  в `last_health_status`.

## 6. Приватные агенты и доступ компаний

Для `visibility: "restricted"`: `PUT /registry/external-agents/{slug}/grants/{company_id}` (204), где
`company_id` — тот же id, что в claim `company_id` бизнес-токена (`profiles.id` бизнеса). Без гранта
движок отвечает так же, как на несуществующий агент: запуск и метаданные — `404 agent_not_found`
(чтобы компании не могли перебором узнать приватные slug'и). Ваш каталожный токен
(`CATALOG_ID`) тоже не увидит такой агент — выдайте ему грант или используйте `marketplace`.

## 7. Запуск

Без изменений по сравнению со встроенными агентами:

```http
POST /agents/fin-docs/run
Authorization: Bearer <бизнес-токен>
{"message": "Счёт №7 от 01.11.2026 на 120 000 ₸ и акт на 30 000 ₸", "language": "ru", "file_ids": [],
 "options": {}, "history": []}
```

```json
{
  "run_id": "5d6de9cc-1699-4f71-84c5-54c076379ef6", "agent": "fin-docs", "agent_version": "1.0.0",
  "status": "success",
  "response": "Найдено сумм в тенге: 2, итого 150 000 ₸; даты: 01.11.2026. Это автоматический черновик...",
  "language": "ru", "sources": [],
  "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "estimated_cost": 0.0, "currency": "USD"},
  "execution_time_ms": 412, "mode": "none", "model": null,
  "data": {"amounts_kzt": [120000.0, 30000.0], "total_kzt": 150000.0, "dates": ["01.11.2026"]},
  "warnings": [], "agent_type": "external_http"
}
```

- `mode: "none"` — движок не вызывал LLM (ответ пришёл от стороннего агента); значение уже входит в ваш
  `Literal`. Новое поле `agent_type` (`builtin` / `external_http`) ваши модели игнорируют — его можно
  добавить в UI.
- `status`: `success` или `escalation_required`; `sources` всегда `[]`; `estimated_cost` `0.0` (движок не платил).
- **`file_ids` для сторонних агентов запрещены** → `422 external_agent_files_not_supported` (документы
  компаний сторонним разработчикам не передаются, пока не согласована политика данных).
- История чата передаётся агенту только при `accepts_history: true`.
- Лимиты пользователя (дневной демо-лимит, rate limit) действуют как для встроенных агентов.
- Автоматических повторов нет; не повторяйте `POST /run` сами.

## 8. Ошибки запуска (ваш `EngineClient` добавит префикс `engine_`)

| HTTP | `code` | Значение |
|---|---|---|
| 404 | `agent_not_found` | нет такого slug, сторонние агенты выключены, или агент `restricted` и у компании нет гранта (доступ запрещён, но существование не раскрывается) |
| 403 | `agent_not_approved` | `approval_status` ≠ `approved` |
| 403 | `agent_disabled` | отключён |
| 422 | `external_agent_files_not_supported` | переданы `file_ids` |
| 413 | `external_agent_request_too_large` | запрос > 64 KB |
| 429 | `external_agent_busy` | превышен лимит одновременных запусков (`Retry-After: 2`) |
| 429 | `external_agent_rate_limited` | агент разработчика ответил 429 (`Retry-After` передаётся) |
| 502 | `endpoint_host_not_allowed`, `endpoint_unresolvable`, `invalid_endpoint` | адрес агента сейчас указывает на запрещённый/непубличный адрес или не резолвится |
| 502 | `external_agent_unavailable` | 5xx или нет соединения |
| 502 | `external_agent_auth_failed` | агент ответил 401/403 (секрет не установлен/устарел) |
| 502 | `external_agent_rejected_request` | агент ответил иным 4xx |
| 502 | `external_agent_redirect_blocked` | агент ответил редиректом |
| 502 | `external_agent_invalid_response` | ответ не по стандарту (в т.ч. сжатый `Content-Encoding`, слишком глубокая вложенность JSON) |
| 502 | `external_agent_response_too_large` | ответ > 256 KB |
| 504 | `external_agent_timeout` | агент не ответил полностью за `timeout_seconds` (общий лимит на соединение, заголовки и тело) |
| 503 | `registry_not_configured` | `EXTERNAL_AGENT_SECRETS_KEY` не задан/некорректен (при запуске) или `REGISTRY_JWT_SECRET` не задан, короче 32 символов или равен `JWT_SECRET` (на `/registry/*`) |

Все коды и статусы укладываются в ваш набор `{403, 404, 413, 415, 422, 429, 502, 503, 504}`. В тексте
ошибок нет URL, IP, секретов и тела ответа агента. У ошибок запуска есть `error.details.run_id` — как и
раньше, `GET /runs/{run_id}` вернёт `status: "error"`, `error_code`, `agent_type: "external_http"`.

## 9. Данные: кто что хранит

| Данные | Backend 2 | AI Engine |
|---|---|---|
| Заявка, решение модерации, карточка, `engine_slug` | ✅ источник истины | — |
| Технический конфиг (URL, auth_method, лимиты, схемы, `approval_status`-зеркало) | ссылка через slug / `backend_ref` | ✅ `external_agents` |
| HMAC-секрет / bearer-токен агента | **не хранить** (показать разработчику и забыть) | ✅ зашифровано (Fernet) |
| Гранты приватных агентов | ✅ решение (кто имеет доступ) | ✅ зеркало (`external_agent_grants`) |
| Журнал запусков | `agent_runs` (UI, биллинг) с уникальным `engine_run_id` | `agent_runs` (технический), + `agent_type`, `external_agent_id`, `external_request_id` |
| Тексты запросов/ответов | на ваше усмотрение | не хранятся |

Синхронизация: движок хранит реестр в своей БД. Чтобы ничего не терялось, `DATABASE_URL` движка должен
указывать на постоянный PostgreSQL (см. RENDER_DEPLOYMENT_GUIDE.md). Дополнительно вы можете сверять
состояние: `GET /registry/external-agents` и повторять `PUT` для каждого одобренного агента — операция
идемпотентна и не меняет секрет (если не передан `auth_secret`).

## 10. Что нужно изменить в Backend 2 (предложение)

1. **Секрет и клиент реестра:** переменная `ENGINE_REGISTRY_JWT_SECRET`; метод `EngineClient.registry(...)`
   с токеном §3.2 (тот же HTTP-клиент, таймаут, разбор ошибок).
2. **Поля заявки** (`agent_submissions` или отдельная server-only таблица): `endpoint_url`, `health_url`,
   `auth_method`, для `bearer` — токен разработчика в server-only виде (либо сразу передавать его в движок
   и не хранить), желаемые `supported_languages`, `capabilities`, `input_schema`, `output_schema`.
3. **Одобрение** (`marketplace.py`, ветка `decision == "approved"` с `engine_slug`): **до**
   `engine.agent_metadata(...)` вызвать `PUT /registry/external-agents/{engine_slug}` с
   `approval_status: "approved"`; если затем RPC `activate_agent_submission` упадёт — вызвать
   `PATCH {"approval_status": "pending"}` (компенсация). `issued_secret` показать разработчику один раз
   (в ответе модератору или через кабинет — см. п. 4) и **не сохранять**.
4. **Кабинет разработчика:** кнопка «Получить новый секрет подписи» → `POST .../rotate-secret` от имени
   сервиса (после проверки, что это владелец агента) → показать один раз.
5. **Отклонение / снятие с публикации / жалоба:** `POST .../disable` или `PATCH {"approval_status": "rejected"}`.
6. **Смена адреса агента:** новая заявка/модерация → `PATCH {"endpoint_url": ...}` (одобрение сбросится) →
   после проверки `PATCH {"approval_status": "approved"}`.
7. **UI:** показывать `agent_type`; для сторонних агентов не предлагать загрузку файлов.

Ваши `execution.py`, `engine_models.py`, `connect_requests`, `agent_runs` менять не обязательно.

## 11. Последовательность целиком

```
Разработчик ── заявка (endpoint_url, health_url, auth_method, схемы) ──► Backend 2: agent_submissions (pending)
Модератор   ── одобрить, engine_slug=fin-docs ──────────────────────────► Backend 2
Backend 2   ── PUT /registry/external-agents/fin-docs (approved) ──────► AI Engine: проверка URL+DNS, секрет
Backend 2   ◄─ 201 {agent, issued_secret} ───────────────────────────────  (секрет → разработчику, не хранить)
Backend 2   ── GET /agents/fin-docs (каталожный токен) ─────────────────► AI Engine: метаданные
Backend 2   ── RPC activate_agent_submission (карточка, auto_connect) ─► Supabase
Разработчик ── устанавливает секрет на своём сервере
Backend 2   ── POST /registry/external-agents/fin-docs/health-check ───► AI Engine ──GET health──► агент
Бизнес      ── подключение (connect_requests, авто-одобрение) ──────────► Backend 2
Бизнес      ── запрос ──► Backend 2 ── POST /agents/fin-docs/run (бизнес-токен) ──► AI Engine
AI Engine   ── проверки (одобрен, активен, видим, лимиты) → DNS → POST (подпись HMAC) ──► агент
AI Engine   ◄─ ответ агента ── проверка формата/размера ── журнал ──► Backend 2 ── agent_runs ──► фронтенд
```

## 12. Что проверено и как

- Автотесты движка (`tests/test_external_agents.py`, 84 теста): регистрация и права, запуск и формат ответа,
  подпись HMAC, отключение/одобрение/гранты, ошибки агента, таймаут, неверный JSON, большой ответ, SSRF
  (localhost, частные IP, DNS, rebinding, редиректы), журнал, лимиты, встроенные агенты.
- Совместимость с **вашими настоящими моделями**: ответы движка прогнаны через `AgentCreate`
  (`marketplace_models.py`), `Execution` и `EngineRunMetadata` (`engine_models.py`) из вашего репозитория —
  без ошибок (локальная проверка, не в CI движка).
- Ваш Backend 2 целиком (Supabase, RPC, UI) с движком **не запускался**: шаги Backend 2 в сценарии
  имитированы его форматами токенов и запросов.
- Настоящий TLS (локально): HTTPS-сервер примера агента с тестовым сертификатом, движок подключается по
  закреплённому IP с SNI — сертификат проверяется по имени хоста, чужое имя отклоняется, неверная подпись → 401.
- Ручная проверка развернутого движка: `scripts/external_agent_smoke_test.py` (см. RENDER_DEPLOYMENT_GUIDE.md §7).
