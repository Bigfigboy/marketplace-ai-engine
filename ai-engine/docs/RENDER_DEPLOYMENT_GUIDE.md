# Render: обновление AI Engine для сторонних агентов (пошагово, с телефона или из браузера)

Инструкция для человека, у которого есть доступ к панели Render (dashboard.render.com). Терминал не нужен.
Разработчик AI Engine доступа к вашей панели не имеет и **ничего на Render не менял и не деплоил**.

> Всё ниже — обновление **существующего** сервиса. Новый сервис для движка не нужен: Backend 2 уже
> обращается к `https://ai-engine-demo.onrender.com` (переменная `ENGINE_URL` в Backend 2).

## 0. Что изменится и что нет

- Встроенные агенты (marketing, support, hr), токены Backend 2, `POST /agents/{slug}/run` — работают как раньше.
- Появляется реестр сторонних агентов (`/registry/...`). Пока вы не зададите новые секреты (шаг 3),
  он выключен (`503 registry_not_configured`), и поведение сервиса не меняется.
- При старте движок сам добавит в базу 2 новые таблицы и 3 колонки (миграция `0002`, только добавление,
  ничего не удаляет).

## 1. Найдите сервис и проверьте текущее состояние

1. Откройте https://dashboard.render.com → войдите → в списке **Services** откройте `ai-engine-demo`
   (если имя другое — тот сервис, чей адрес указан в Backend 2 как `ENGINE_URL`).
2. Откройте в новой вкладке `https://ai-engine-demo.onrender.com/health` (первый запрос после «сна» идёт до минуты).
   Запишите `version`, `llm_provider` — пригодится для сравнения.
3. В сервисе: **Settings → Build & Deploy → Branch** — запишите текущую ветку (нужно для отката).
4. **Events** (или **Deploys**) — запишите последний успешный деплой (дата / коммит).

## 2. Подготовьте секреты

Нужны две новые случайные строки. Сгенерируйте каждую в менеджере паролей (Apple Passwords / Google
Password Manager / 1Password / Bitwarden): **48 символов, только буквы и цифры**. Если в форме Render есть
кнопка **Generate** — можно использовать её.

| Переменная | Что это | Кому ещё нужна |
|---|---|---|
| `REGISTRY_JWT_SECRET` | ключ, которым Backend 2 подписывает команды «зарегистрировать/отключить агента» | **тот же** текст — в Backend 2 как `ENGINE_REGISTRY_JWT_SECRET` (передайте напарнику в закрытом чате) |
| `EXTERNAL_AGENT_SECRETS_KEY` | ключ шифрования секретов агентов в базе | только движку. **Никогда не меняйте** после регистрации агентов (иначе секреты не расшифруются — придётся выдавать новые всем агентам) |

Правила: не короче 32 символов; `REGISTRY_JWT_SECRET` **не равен** `JWT_SECRET` и ключам Supabase (иначе
реестр останется выключенным — это защита). Не храните секреты в GitHub, заметках, скриншотах.

## 3. Постоянная база данных (обязательно до регистрации агентов)

На бесплатном Render диск сервиса стирается при каждом перезапуске: без внешней базы зарегистрированные
агенты пропадут. Используйте ту же базу Supabase, что и Backend 2, но **отдельную схему** `ai_engine`
(таблицы движка не смешиваются с таблицами Backend 2 и не видны через Supabase Data API).

1. Supabase → ваш проект → **SQL Editor** → **New query** → выполните (один раз):
   ```sql
   create schema if not exists ai_engine;
   ```
   Не добавляйте `ai_engine` в **Exposed schemas** (Settings → API).
2. Supabase → кнопка **Connect** (вверху проекта) → **Session pooler** → скопируйте URI вида
   `postgresql://postgres.<ref>:[YOUR-PASSWORD]@aws-0-<регион>.pooler.supabase.com:5432/postgres`.
   Session pooler нужен потому, что прямое подключение Supabase работает по IPv6, а Render — по IPv4.
   Transaction pooler (порт 6543) **не используйте**.
3. Соберите значение `DATABASE_URL`:
   - `postgresql://` замените на `postgresql+psycopg://`;
   - вместо `[YOUR-PASSWORD]` — пароль базы (Supabase → Project Settings → Database). Если в пароле есть
     символы `@ : / ? # % &`, лучше сбросьте пароль на буквы и цифры (сброс пароля затронет Backend 2,
     только если он подключается к базе паролем — по умолчанию он использует ключи API, а не пароль);
   - в конец добавьте `?options=-csearch_path%3Dai_engine`.

   Итог: `postgresql+psycopg://postgres.<ref>:<пароль>@aws-0-<регион>.pooler.supabase.com:5432/postgres?options=-csearch_path%3Dai_engine`

Альтернатива — бесплатная PostgreSQL на Render (**New → Postgres**, Internal Database URL с заменой на
`postgresql+psycopg://`). Но бесплатная база Render удаляется через 30 дней (проверьте текущие условия) —
только для короткого теста.

## 4. Переменные окружения

Сервис → **Environment** → **Add Environment Variable**.

**Уже должны быть (проверьте, не меняйте значения):**

| Переменная | Значение |
|---|---|
| `JWT_SECRET` | = `ENGINE_JWT_SECRET` в Backend 2 |
| `JWT_ALGORITHM` | `HS256` |
| `JWT_AUDIENCE` | `ai-engine` |
| `JWT_ISSUER` | `marketplace-backend` |
| `DEMO_API_KEY`, `LLM_PROVIDER`, `APP_ENV`, `DEMO_MODE`, `DAILY_RUN_LIMIT_PER_USER`, … | как сейчас |

Если `JWT_AUDIENCE` / `JWT_ISSUER` отсутствуют — добавьте (значения выше совпадают с `render.yaml` Backend 2).

**Новые:**

| Переменная | Значение | Обязательна |
|---|---|---|
| `REGISTRY_JWT_SECRET` | из шага 2 | да |
| `EXTERNAL_AGENT_SECRETS_KEY` | из шага 2 | да |
| `DATABASE_URL` | из шага 3 | да (для постоянного реестра) |
| `EXTERNAL_AGENTS_ENABLED` | `true` (поставьте `false`, чтобы мгновенно выключить запуск сторонних агентов) | нет |
| `EXTERNAL_AGENT_ALLOWED_HOST_SUFFIXES` | пусто = любой публичный домен; можно ограничить, например `onrender.com,example-developer.kz` | нет |

Нажмите **Save Changes**. Render предложит перезапуск/деплой — переходите к шагу 5 (если деплой начался
сам, дождитесь его и всё равно выполните шаг 5, чтобы выбрать правильную ветку).

## 5. Ветка и деплой (только после согласования)

1. **Settings → Build & Deploy → Branch** → `claude/keen-shannon-qawv3n` (или ветка, куда это смержат
   после ревью) → **Save**.
2. **Auto-Deploy** оставьте выключенным (`No`) — деплой только вручную.
3. Вверху сервиса **Manual Deploy → Deploy latest commit**.
4. **Logs**: дождитесь строк `"event": "startup"` и `Your service is live`. Предупреждения:
   - `external_agent_registry_on_ephemeral_storage` — `DATABASE_URL` не задан, база временная (шаг 3);
   - `external_agent_registry_disabled` — `REGISTRY_JWT_SECRET` короче 32 символов или равен `JWT_SECRET`;
   - `external_agent_secrets_key_invalid` — `EXTERNAL_AGENT_SECRETS_KEY` слишком короткий.

   Ошибка подключения к базе (`OperationalError`, `password authentication failed`, `could not translate
   host name`) — проверьте `DATABASE_URL` (шаг 3) или удалите переменную, чтобы вернуться к временной базе.

## 6. Проверка после деплоя

Откройте `https://ai-engine-demo.onrender.com/health`. Должно быть:

```json
"database_backend": "postgresql",
"external_agents": {"enabled": true, "registry_configured": true, "secrets_key_configured": true, "approved_count": 0}
```

- `database_backend: "sqlite"` → `DATABASE_URL` не применился.
- `registry_configured: false` → проблема с `REGISTRY_JWT_SECRET` (см. логи).
- Откройте `/demo/` и проверьте встроенного агента (например, Marketing) — должен работать как раньше.
- В Supabase → **Table Editor** → схема `ai_engine` → появились таблицы `external_agents`, `agent_runs` и др.

## 7. Тест со сторонним агентом (по желанию, нужен компьютер с Python у вас или напарника)

1. Разверните пример агента вторым бесплатным сервисом: **New → Web Service** → этот репозиторий →
   ветка `claude/keen-shannon-qawv3n` → **Root Directory** `ai-engine/examples/third_party_agent` →
   Runtime **Python** → Build Command `pip install -r requirements.txt` → Start Command
   `uvicorn agent_app:app --host 0.0.0.0 --port $PORT` → Instance **Free**. Переменная
   `KEME_AGENT_SECRET` — временно любое значение (настоящее выдаст движок на шаге 3 ниже).
2. Откройте `https://<имя-агента>.onrender.com/health` → `{"status":"ok"}` (это также «будит» сервис).
3. На компьютере (из папки `ai-engine`, с установленными `requirements.txt`) задайте переменные
   `REGISTRY_JWT_SECRET`, `JWT_SECRET` (те же, что на Render) и выполните:
   ```bash
   python scripts/external_agent_smoke_test.py --engine https://ai-engine-demo.onrender.com --endpoint https://<имя-агента>.onrender.com/keme/run --health https://<имя-агента>.onrender.com/health
   ```
   Скрипт зарегистрирует агента **приватным** (в каталоге маркетплейса он не появится), покажет один раз
   секрет подписи → вставьте его в `KEME_AGENT_SECRET` сервиса агента → дождитесь перезапуска → Enter.
   Ожидаемо: `[health-check] ok: True`, `[run] HTTP 200`, `agent_type=external_http`, `mode=none`,
   `total_kzt: 150000`, затем `[disable] HTTP 200`.

Без компьютера этот шаг выполнит Backend 2 после интеграции (см. THIRD_PARTY_AGENT_BACKEND2_INTEGRATION.md).
Бесплатный сервис агента «засыпает»: если первый запуск дал `external_agent_timeout`, откройте его
`/health` в браузере и повторите.

## 8. Логи

Сервис → **Logs**, поиск по словам:
- `external_agent_upserted`, `external_agent_patched`, `external_agent_enabled` / `external_agent_disabled`, `external_agent_secret_rotated`,
  `external_agent_grant_added` / `_revoked` — изменения реестра (кто: `actor`);
- `external_agent_http` — вызовы агентов (slug, HTTP-статус, длительность; без URL, текста и секретов);
- `agent_run` / `agent_crashed` — итог запусков.
В логах не должно быть секретов, токенов, текстов пользователей. Если увидите — сообщите разработчику.

## 9. Откат

| Ситуация | Действие |
|---|---|
| Срочно остановить сторонних агентов | Environment → `EXTERNAL_AGENTS_ENABLED=false` → Save (встроенные агенты работают) |
| Вернуть прежнюю версию кода | **Events/Deploys** → прошлый успешный деплой → **Rollback** (или верните ветку из шага 1.3 и Manual Deploy). **Если задан `DATABASE_URL`**, перед откатом добавьте `AUTO_MIGRATE=false`: старая версия не знает миграцию `0002` и без этого не запустится (проверено: `Can't locate revision identified by '0002'`). Новые таблицы старой версии не мешают |
| Проблемы с базой | удалите `DATABASE_URL` → движок вернётся к временной SQLite (реестр пустой, данные в Supabase сохранятся) |
| Утечка `REGISTRY_JWT_SECRET` | новый секрет в Render и в Backend 2 одновременно; агенты и их секреты не затрагиваются |
| Утечка секрета агента | Backend 2 вызывает `rotate-secret` для этого агента |

Таблицы в схеме `ai_engine` при откате не удаляются; удалять их вручную не нужно.

## 10. Чего не делать

- Не включайте Auto-Deploy и не деплойте `main` без согласования.
- Не меняйте `EXTERNAL_AGENT_SECRETS_KEY` после регистрации агентов.
- Не используйте `JWT_SECRET` или ключи Supabase в качестве `REGISTRY_JWT_SECRET`.
- Не публикуйте значения переменных в чатах, GitHub, скриншотах.
