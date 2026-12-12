# SDD: Переход `mcp-coop-dynamic-harness` на Cloud-Native Remote MCP 2+ платформу и Глобальный Плагин

**Статус:** Implemented (`mcp-coop-dynamic-harness`)  
**Дата:** 2026-12-12  
**Репозиторий:** `git@github.com:MCP-COOP-ORG/mcp-coop-dynamic-harness.git`  
**Приоритетный клиент:** единый формат глобального плагина `plugins/mcp-coop/` (ключ MCP `"harness"`, совместимый с Antigravity / Claude Code / Cursor)  
**Стандарт протокола:** MCP `2026-07-28` (`mcp>=2.3.0`, Stateless Streamable HTTP) + MCP Authorization Spec (`OAuth 2.1`)

> **Назначение этого документа:** Единый самодостаточный источник истины (`Single Source of Truth`) для разработчиков и ИИ-агентов. Фиксирует **зачем** выполнена трансформация в Cloud-Native MCP 2+, **какие контракты** действуют на стыках модулей, **какие файлы** относятся к каждому контуру и **какие инварианты** запрещено нарушать.

---

## 1. Суть архитектуры (человеческим языком)

Изначально система работала как локальная утилита с тяжёлым CLI-инжектором (`cli init`, копирование файлов в каждый репозиторий и синхронизация `~/.mcp-coop-agentic-factory`), а сам MCP-эндпоинт `/mcp` работал через ручную JSON-RPC заглушку старого образца (`2025-03-26`), которую агент почти не использовал.

Целевая архитектура — **современная облачная MCP 2+ платформа (`mcp-coop-dynamic-harness`)**:

1. **Cloud-Native сервис:** ядро поднимается в Docker (локально или на облачном инстансе), хранит все знания (память, скиллы, правила, граф контекста, телеметрию) в PostgreSQL 18 + pgvector и Redis 7 с изоляцией по `(tenant_id, project_id)` и **никак не зависит от локальной файловой системы** разработчика.
2. **Отказ от CLI в рабочем процессе:** локальный CLI (`src/cli/*`) выведен из рабочего контура и сохранён в репозитории как **архив (legacy)**. Вместо него работает **один ультра-тонкий глобальный плагин `plugins/mcp-coop/`** с ключом `"harness"` (подключается один раз глобально и работает во всех проектах).
3. **Нативный MCP 2+ (`2026-07-28`):** ручной JSON-RPC обработчик в `src/core/mcp/server.py` заменён на официальный `MCPServer` из `mcp>=2.3.0` (Stateless Streamable HTTP) с полным набором абстракций — **Tools, Resources, Prompts, MCP Apps, Elicitation, Tasks** и **OAuth 2.1**.
4. **Чистая 3-уровневая доставка инструкций (без `rules/AGENTS.md` в плагине):** `AGENTS.md` остаётся строго территорией конкретного проекта. Знание о том, как работать с платформой, доставляется через:
   * нативное поле `instructions` самого `MCPServer` (работает во всех MCP-клиентах),
   * один лёгкий `skills/mcp-coop/SKILL.md` внутри плагина (паттерн `context7`, ~50 токенов в индексе),
   * точечные напоминания из хуков в нужный момент (`PreInvocation`, `PostToolUse`, `Stop`).
5. **Все 5 фаз жизненных хуков активны:** `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop` работают как единая событийная шина через 15-строчный fail-open `hooks/bridge.sh` внутри плагина, а политики, guardrails и сбор метрик (включая `PreToolUse`) управляются централизованно на сервере.

---

## 2. Бизнес-кейсы (Зачем это нужно)

| ID | Бизнес-кейс | Прежняя боль | Целевая ценность |
| :--- | :--- | :--- | :--- |
| **BC-1** | **Zero-Touch подключение проектов** | Каждый новый проект требовал `cli init`, генерации файлов, синхронизации и последующей уборки. | Глобальный плагин ставится один раз и автоматически работает во всех репозиториях, не оставляя мусора в Git. |
| **BC-2** | **Облачный «единый мозг» для IDE и CLI-агентов** | Знания и харнес были привязаны к локальной машине и путям на диске. | Сервис хостится на локальном или облачном инстансе; Antigravity, Claude Code и Cursor ходят в одну защищённую базу знаний. |
| **BC-3** | **Живой, а не «мёртвый» MCP** | Агент был подключён к MCP, но делал 0 вызовов `coop_*` (не было `instructions`, скилла-триггера, Resources/Prompts). | Агент осознанно подгружает скиллы (`coop_get_skill`), читает Resources, записывает решённые баги (`coop_learn_memory`) и обновляет граф (`coop_upsert_context_node`). |
| **BC-4** | **Готовность к продакшену и маркетплейсу** | Не было авторизации, разделения тенантов/проектов, порт был прибит к `127.0.0.1`. | Полноценный **MCP OAuth 2.1** (PKCE + refresh tokens) + изоляция `tenant_id`/`project_id` + Stateless HTTP (переживает рестарты и масштабирование). |
| **BC-5** | **Платформенная расширяемость** | Самописный JSON-RPC блокировал UI-виджеты, подтверждения и асинхронные задачи. | Нативные абстракции MCP 2+ (Apps, Elicitation, Tasks) позволяют добавлять новые фичи без переделки транспорта. |

---

## 3. Юзкейсы (Сценарии использования)

### UC-1: Подключение к платформе через OAuth 2.1
1. Пользователь устанавливает глобальный плагин `mcp-coop` (в Antigravity / Claude Code / Cursor) с ключом сервера `"harness"` и указывает URL инстанса (`https://harness.example.com/mcp` или локальный `http://127.0.0.1:8787/mcp`).
2. Клиент запрашивает `/.well-known/oauth-protected-resource`, проходит стандартный поток **OAuth 2.1 + PKCE (`S256`)** и получает `access_token` + `refresh_token`.
3. Все последующие MCP-запросы и хуки авторизуются через `Authorization: Bearer <token>` и изолируются внутри `tenant_id` пользователя.
4. Для локального Docker-инстанса доступен явный `AUTH_MODE=dev` (локальный dev-токен / `tenant_id='default'` без внешнего IdP).

### UC-2: Единая событийная шина 5 хуков (Dynamic Harness + Observability)
1. **`SessionStart`:** плагин передаёт `project_id` (и опционально подсказки стека). Сервер возвращает стартовый контекст и проверяет, нужен ли 7-day maintenance.
2. **`PreInvocation`:** сервер выполняет гибридный поиск (pgvector + lexical + SEO) и возвращает релевантные правила, Progressive Disclosure подсказки скиллов и Error Recovery RAG.
3. **`PreToolUse`:** сервер собирает метрики намерений/частоты вызовов инструментов и исполняет серверные guardrails (предупреждение/блокировка опасных команд, аудит политик).
4. **`PostToolUse`:** сервер захватывает ошибки (включая non-zero exit codes), обновляет рабочую память в Redis, считает латентность/успешность тулов и фиксирует восстановление после сбоя.
5. **`Stop`:** сервер оценивает сессию и при наличии решённых нетривиальных ошибок напоминает агенту зафиксировать урок через `coop_learn_memory` и обновить граф.
* **Инвариант:** любой сетевой сбой или таймаут `bridge.sh` работает **строго fail-open** (`{}` + `exit 0` за ≤3с).

### UC-3: Активная работа агента с MCP 2+
1. По хинту `[Available Skill Hint]: fastmcp` из `PreInvocation` агент вызывает `coop_get_skill(slug="fastmcp")` и получает полный чеклист.
2. При расследовании бага агент вызывает `coop_search_memory` или читает ресурс `coop://project/{project_id}/context-index`.
3. После фикса ошибки агент вызывает `coop_learn_memory`; после структурного изменения архитектуры — `coop_upsert_context_node`.

### UC-4: Безопасная эволюция Harness через Elicitation
1. Агент вызывает `coop_propose_harness_edit` или `coop_publish_skill`.
2. После валидации (`Propose -> Probe`) сервер инициирует **MCP Elicitation** (форма подтверждения с превью изменений), либо выполняет безопасный fallback (возвращает статус `confirmation_required` / `probed` без молчаливой перезаписи), если клиент не поддерживает Elicitation.

### UC-5: Долгие операции через MCP Tasks
1. Вызов `coop_run_maintenance` (дистилляция, дедупликация, очистка шума, backfill эмбеддингов) мгновенно возвращает **MCP Task handle**.
2. Клиент отслеживает прогресс через `tasks/get` или отменяет через `tasks/cancel`, не блокируя HTTP-соединение.

### UC-6: Интерактивный UI прямо в интерфейсе агента (MCP Apps)
1. Вызовы `coop_get_factory_status` и `coop_query_context_graph` возвращают не только JSON для модели, но и ссылку/данные для **MCP App UI**, отображая дашборд статуса и граф связей прямо в окне агента.

---

## 4. Целевая архитектура и абстракции

```mermaid
flowchart LR
    subgraph ClientSide["Клиентский слой (Antigravity / Claude Code / Cursor)"]
        Plugin["Глобальный плагин mcp-coop\n(plugin.json + mcp_config.json [harness] + hooks.json + skills/mcp-coop/SKILL.md)"]
        Bridge["hooks/bridge.sh\n(~15 строк curl, fail-open, <=3s)"]
        Plugin --> Bridge
    end

    subgraph CloudCore["Облачное / Локальное ядро (Docker: FastAPI + mcp 2.3.0)"]
        Auth["Auth & OAuth 2.1 Layer\n(Protected Resource Metadata + PKCE + AuthContext)"]
        MCPGw["Native MCP 2+ Gateway (/mcp)\nStateless Streamable HTTP (2026-07-28)\nInstructions | Tools | Resources | Prompts | Tasks | Elicitation | Apps"]
        HooksGw["Lifecycle Hooks Bus (/api/hooks/*)\nSessionStart | PreInvocation | PreToolUse | PostToolUse | Stop"]
        Domain["Domain & Application Services\nDynamic RAG | DecisionEngine | Memory | Graph | Maintenance | Visualizer"]

        Auth --> MCPGw
        Auth --> HooksGw
        MCPGw --> Domain
        HooksGw --> Domain
    end

    subgraph Storage["Хранилище знаний"]
        PG[("PostgreSQL 18 + pgvector\n(7 таблиц + oauth_* + mcp_tasks,\nизоляция tenant_id + project_id)")]
        Redis[("Redis 7\n(сессии, счётчики, кэш, статусы задач)")]
    end

    Plugin -- "MCP 2+ Streamable HTTP (Bearer)" --> Auth
    Bridge -- "HTTPS POST (Bearer, fail-open)" --> Auth
    Domain --> PG
    Domain --> Redis
```

### Структура глобального плагина (без `rules/AGENTS.md`)

```text
plugins/mcp-coop/                  # (эталон в репо, ставится глобально в ~/.gemini/config/plugins/mcp-coop/)
├── plugin.json                    # Манифест плагина (name: "mcp-coop", displayName: "MCP-COOP Dynamic Harness")
├── mcp_config.json                # Ключ "harness" -> URL удалённого/локального /mcp (макс. имя тула 51 симв. <= 60)
├── hooks.json                     # Все 5 фаз жизненного цикла -> ./hooks/bridge.sh <phase>
├── hooks/
│   └── bridge.sh                  # ~15 строк curl (env MCP_COOP_URL, MCP_COOP_TOKEN, MCP_COOP_PROJECT_ID, timeout 3s, fail-open {})
└── skills/
    └── mcp-coop/
        └── SKILL.md               # Компактный скилл-триггер (~50 токенов в индексе) о том, когда звать coop_* / Resources / Prompts
```

---

## 5. Детальные контракты на границах модулей

### 5.1. Контракт `AuthContext` и OAuth 2.1 (`src/core/auth/`)

* **Типы и модель:**
  * `AuthMode(StrEnum)`: `OAUTH = "oauth"`, `DEV = "dev"` (конфигурируется через `AUTH_MODE` в `CoreSettings`, по умолчанию `dev` для локального Docker, `oauth` для облака).
  * `AuthContext` (immutable `BaseModel` / `dataclass`):
    * `tenant_id: str` (для `dev` — `"default"`),
    * `user_id: str` (для `dev` — `"local-dev"`),
    * `client_id: str`,
    * `scopes: tuple[str, ...]`,
    * `auth_mode: AuthMode`.
* **Обязательные HTTP-эндпоинты OAuth 2.1 (MCP Authorization Spec):**
  * `GET /.well-known/oauth-protected-resource` и RFC 9728 alias `GET /.well-known/oauth-protected-resource/mcp` — метаданные защищённого ресурса (`resource`, `authorization_servers`, `scopes_supported`, `bearer_methods_supported: ["header"]`), валидируемые через `mcp.shared.auth.ProtectedResourceMetadata`.
  * `GET /.well-known/oauth-authorization-server` — метаданные AS (`issuer`, `authorization_endpoint`, `token_endpoint`, `registration_endpoint`, `code_challenge_methods_supported: ["S256"]`, `grant_types_supported: ["authorization_code", "refresh_token"]`, `token_endpoint_auth_methods_supported: ["none", "client_secret_post"]`), валидируемые через `mcp.shared.auth.OAuthMetadata`. *(Примечание: встроенный `mcp.server.auth.routes.create_auth_routes` в `mcp 2.3.0` жёстко фиксирует корневые пути `/authorize`, `/token`, `/register`, поэтому используется собственный FastAPI-маршрутизатор `/oauth/*` с переиспользованием Pydantic-контрактов `mcp.shared.auth` и явной зависимостью `PyJWT>=2.10.0` в `pyproject.toml`).*
  * `POST /oauth/register` — Dynamic Client Registration (RFC 7591) для автоматической регистрации MCP-клиентов (Antigravity, Claude Code, Cursor).
  * `GET /oauth/authorize` + `POST /oauth/authorize` — выдача authorization code с обязательным PKCE (`code_challenge`, `code_challenge_method=S256`).
  * `POST /oauth/token` — обмен `authorization_code` (с проверкой `code_verifier`) и ротируемого `refresh_token` на подписанные JWT `access_token` (`HS256`) + `refresh_token`.
* **Поведение Middleware:**
  * В `AUTH_MODE=oauth`: отсутствие/невалидность `Authorization: Bearer <jwt>` на `/mcp` и `/api/hooks/*` возвращает `401 Unauthorized` + заголовок `WWW-Authenticate: Bearer resource_metadata="<base_url>/.well-known/oauth-protected-resource"`.
  * Публичные маршруты без токена: `/health`, `/.well-known/*`, `/oauth/*`.
  * В `AUTH_MODE=dev`: если токен не передан, создаётся `AuthContext(tenant_id="default", user_id="local-dev", ...)`; если передан `X-Tenant-ID` в тестах/dev, допускается переопределение для проверки изоляции.

### 5.2. Контракт безопасной миграции PostgreSQL 18 (`src/core/db/postgres.py`)

> **Инвариант Zero Data Loss:** существующие данные при миграции из старой БД `mcp_coop_agentic_factory` в `mcp_coop_dynamic_harness` **не должны быть потеряны или сломаны**.

* Все 7 существующих таблиц получают идемпотентную миграцию (`ALTER TABLE ... ADD COLUMN IF NOT EXISTS`) и безопасный backfill:
  1. `projects`: `tenant_id TEXT NOT NULL DEFAULT 'default'`, `project_slug TEXT NOT NULL DEFAULT ''`, ослабление `workspace_path DROP NOT NULL` (сохраняя `UNIQUE` на ненулевом `workspace_path` для обратной совместимости `ON CONFLICT (workspace_path)`) + уникальный частичный индекс `(tenant_id, project_slug) WHERE project_slug <> ''` после backfill существующих строк.
  2. `harness_components`: `tenant_id TEXT NOT NULL DEFAULT 'default'` + индекс `(tenant_id, slug)` при сохранении обратной совместимости `UNIQUE (slug)` для `seed.py` (глобальные системные сиды имеют `tenant_id = 'default'` и доступны на чтение всем тенантам как базовый слой).
  3. `memories`: `tenant_id TEXT NOT NULL DEFAULT 'default'`, `project_id TEXT NOT NULL DEFAULT ''` (+ backfill по `projects.workspace_path`).
  4. `hook_events`: `tenant_id TEXT NOT NULL DEFAULT 'default'`, `project_id TEXT NOT NULL DEFAULT ''`.
  5. `decision_providers`: `tenant_id TEXT NOT NULL DEFAULT 'default'` + индекс `(tenant_id, name)` (с сохранением `UNIQUE (name)` для `RuntimeProviderPool` до перевода пула на per-tenant upsert).
  6. `session_compactions`: `tenant_id TEXT NOT NULL DEFAULT 'default'`, `project_id TEXT NOT NULL DEFAULT ''`.
  7. `project_context_nodes`: уже имеет `project_id UUID REFERENCES projects(id) ON DELETE CASCADE` — добавляются `tenant_id TEXT NOT NULL DEFAULT 'default'` и `project_slug TEXT NOT NULL DEFAULT ''`, ослабляется `workspace_path DROP NOT NULL` (`DEFAULT ''`), выполняется backfill `project_slug` из `projects`, добавляется уникальный индекс `(tenant_id, project_slug, node_id) WHERE project_slug <> ''` при сохранении `UNIQUE (workspace_path, relative_path)` для обратной совместимости.
* Новые таблицы:
  8. `oauth_clients` (`client_id`, `client_name`, `redirect_uris`, `grant_types`, `created_at`).
  9. `oauth_tokens` (`token_hash`, `token_type` [`auth_code` | `refresh`], `tenant_id`, `user_id`, `client_id`, `code_challenge`, `scopes`, `expires_at`, `revoked_at`).
  10. `mcp_tasks` (`task_id`, `tenant_id`, `tool_name`, `status` [`pending` | `running` | `completed` | `failed` | `cancelled`], `progress`, `result_json`, `error_text`, `created_at`, `updated_at`).

### 5.3. Контракт MCP 2+ поверхности (`src/core/mcp/`)

* **Транспорт:** нативный `MCPServer` из `mcp>=2.3.0` (`name="mcp-coop-dynamic-harness"`, `stateless_http=True`, `json_response=True`, Streamable HTTP на `/mcp` через `StreamableHTTPASGIApp(mcp.session_manager)` и `Route("/mcp", ...)`, `instructions=MCP_SERVER_INSTRUCTIONS`, `TransportSecuritySettings` под управлением `CoreSettings` без `421 Invalid Host` за прокси). Поддерживаются как `2025-*` (`initialize`), так и `2026-07-28` (`server/discover`), JSON-RPC батч-массивы по стандарту MCP 2+ отклоняются. Статические ресурсы `@mcp.resource` в `mcp 2.3.0` не принимают `ctx: Context` и читают `AuthContext` через `ContextVar`.
* **10 Tools (все принимают `project_id: str = ""` вместо локальных путей ФС; `tenant_id` берётся строго из `AuthContext`, никогда из аргументов клиента; полное имя в клиенте `mcp_mcp-coop_harness_<tool>` ≤ 51 симв.):**

| Tool | Read/Write | Расширения MCP 2+ | Назначение |
| :--- | :--- | :--- | :--- |
| `coop_search_memory` | Read | — | Гибридный поиск (pgvector + FTS + trgm) по памяти и сводкам сессий. |
| `coop_learn_memory` | Write | — | Запись проверенного симптома/решения с векторизацией. |
| `coop_get_skill` | Read | — | Загрузка полного Markdown-контента скилла по `slug` (Progressive Disclosure). |
| `coop_propose_harness_edit` | Write | **Elicitation** | Предложение/правка правила/guardrail (`Propose -> Probe -> Compose`). |
| `coop_publish_skill` | Write | **Elicitation** | Публикация нового скилла с RU/EN SEO keywords и эмбеддингом. |
| `coop_query_context_graph` | Read | **MCP Apps** | Подграф знаний из PostgreSQL по `(tenant_id, project_id, node_id, depth)`. |
| `coop_upsert_context_node` | Write | — | Создание/обновление узла графа в PostgreSQL с валидацией DAG (без записи на диск). |
| `coop_get_factory_status` | Read | **MCP Apps** | Статус БД, Redis, эмбеддингов, провайдеров и статистики знаний *(имя сохранено для обратной совместимости)*. |
| `coop_manage_decision_providers` | Write | — | Управление приоритетом/circuit breaker провайдеров тенанта (без утечки ключей). |
| `coop_run_maintenance` | Write | **Tasks** | Асинхронный запуск дистилляции, очистки и backfill эмбеддингов. |

* **4 Resources:**
  * `coop://factory/status` *(URI сохранён для обратной совместимости)*
  * `coop://skills/catalog`
  * `coop://project/{project_id}/context-index`
  * `coop://project/{project_id}/memories/recent`
* **3 Prompts:**
  * `record-lesson`
  * `audit-harness`
  * `plan-with-context`
* **3 Платформенных расширения:**
  * **Tasks (`src/core/mcp/tasks.py`):** реализует `TasksExtension(mcp.server.extension.Extension)` (`identifier="io.modelcontextprotocol/tasks"`, `MethodBinding` для `tasks/get`, `tasks/cancel`, `tasks/list`, `tasks/result`), хранит состояние в `mcp_tasks` (PostgreSQL) + быстрый статус в Redis, поддерживает `create`, `get`, `cancel`, `list`, `result` и реальную отмену фонового `asyncio.Task` с изоляцией по `tenant_id`.
  * **Elicitation (`src/core/mcp/elicitation.py`):** двухпротокольный + fallback конвейер — на `2026-07-28` с capability `elicitation` использует stateless round-trip `InputRequiredResult` / `ctx.input_responses`; на `2025-*` с back-channel вызывает `ctx.elicit()`; при отсутствии capability/back-channel возвращает структурированный `status="confirmation_required"` (или применяет при явном `confirmed=True`).
  * **MCP Apps (`src/core/mcp/apps.py`):** использует `mcp.server.apps.Apps` (`APP_MIME_TYPE="text/html;profile=mcp-app"`), регистрирует self-contained HTML UI-ресурсы (`ui://mcp-coop/status`, `ui://mcp-coop/context-graph` без внешних CDN под строгий CSP, с `hostContext`/theme переменными и `ui/initialize` bridge) и привязывает их через `@apps.tool(...)` к `coop_get_factory_status` и `coop_query_context_graph`.

### 5.4. Контракт `hooks/bridge.sh` и 5 хуков (`src/core/api/routes_hooks.py`)

* Переменные окружения `bridge.sh`:
  * `MCP_COOP_URL` (по умолчанию `http://127.0.0.1:8787`),
  * `MCP_COOP_TOKEN` (опционально в dev, обязательно в cloud `Authorization: Bearer $MCP_COOP_TOKEN`),
  * `MCP_COOP_PROJECT_ID` (опционально; передаётся в заголовке `X-MCP-Coop-Project`, а при отсутствии сервер выводит `project_id` из `workspacePaths`/`cwd` входного payload без чтения диска).
* Обязательное поведение `hooks.json` и `bridge.sh`:
  * Файл `hooks.json` располагается в корне плагина; хост запускает команды с `cwd == <корень плагина>`, поэтому все 5 фаз вызывают `"./hooks/bridge.sh <phase>"`.
  * `bridge.sh` (POSIX `sh`, `chmod +x`) читает JSON из `stdin`, отправляет `POST "$MCP_COOP_URL/api/hooks/$1"` с заголовком `X-MCP-Coop-Client: thin-plugin` и таймаутами `--connect-timeout 1 --max-time 3`.
  * При любой ошибке сети, не-2xx статусе (`-f`) или пустом ответе печатает `{}` в `stdout` и завершается с `exit 0` (строгий fail-open).
* Серверные улучшения по 5 фазам:
  * **Zero Local FS:** `SessionStart`, `PreInvocation` и `_resolve_project_context` больше не читают `.context/index.md` и `.context/harness.json` с диска; недостающий `context_index_md` и оверрайды загружаются из PostgreSQL (`projects`, `project_context_nodes`) по `(tenant_id, project_id)`. При `X-MCP-Coop-Client: thin-plugin` `SessionStart` не компилирует и не возвращает `_syncFiles`.
  * `PreToolUse` классифицирует намерение и уровень риска (`intent_category`, `risk_level`), считает пер-сессионную частоту вызовов инструмента в Redis, и применяет серверные guardrails из `harness_components` (`tenant_id IN ($1, 'default')`) + защиту чувствительных путей, объединяя вердикты по `ACTION_PRECEDENCE`.
  * Все 5 фаз изолируют Redis-ключи сессии для `tenant_id != 'default'` и пишут `tenant_id` (`$7`) + `project_id` (`$8`) в `hook_events` с сохранением позиций `$1..$6` и payload trimming (~1–2 KB).
  * `PreInvocation` / `PostToolUse` / `Stop` включают точечные подсказки с точными именами MCP-инструментов (`coop_get_skill`, `coop_search_memory`, `coop_learn_memory`, `coop_upsert_context_node`).

---

## 6. Жёсткие инварианты

1. **Без `rules/AGENTS.md` в глобальном плагине:** инструкции доставки — только через `MCPServer(instructions=...)`, `skills/mcp-coop/SKILL.md` и хуки.
2. **Лимит длины имён MCP-инструментов:** ключ сервера `"harness"` + плагин `"mcp-coop"` обеспечивают `len("mcp_mcp-coop_harness_<tool>") <= 51` (запас относительно лимитов Cursor ≤ 60 и OpenAI/Anthropic/Gemini ≤ 64).
3. **Чистые границы и отсутствие круговых импортов:** новые модули (`auth/`, `mcp/tasks.py`, `mcp/apps.py`, `mcp/resources.py`) не тянут циклические зависимости.
4. **Zero-Hardcode + Языковой стандарт:** никаких магических чисел/строк (константы, enums, `CoreSettings`); код и идентификаторы на **английском**, архитектурные докстринги на **русском**.
5. **Тесты и регрессия:** запускаются через `.venv/bin/pytest -q`; все тесты + 44-кейсовый `tests/evals/skills_routing_golden.jsonl` (Recall ≥ 90%, 0 leaks) должны оставаться зелёными.

---

## 7. Acceptance Criteria (Критерии приёмки)

### AC-1: Нативный протокол MCP 2+ (`2026-07-28`)
- [x] Эндпоинт `/mcp` работает на нативном `MCPServer` из `mcp>=2.3.0` (`stateless_http=True`); ручной `handle_jsonrpc` удалён.
- [x] После перезапуска контейнера `core` подключённый агент продолжает успешно вызывать инструменты без переподключения сессии.
- [x] `initialize` возвращает актуальный `protocolVersion` и непустое поле `instructions`.
- [x] Валидно работают `tools/list`, `tools/call`, `resources/list`, `resources/read`, `prompts/list`, `prompts/get`.

### AC-2: Авторизация OAuth 2.1 и мультитенантность
- [x] Работают `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, `/oauth/register`, `/oauth/authorize` (PKCE `S256`), `/oauth/token` (authorization_code + refresh_token).
- [x] В `AUTH_MODE=oauth` запрос без валидного Bearer-токена на `/mcp` или `/api/hooks/*` возвращает `401` с `WWW-Authenticate: Bearer resource_metadata=...`.
- [x] Тест на изоляцию подтверждает: данные `tenant_A` (memories, context nodes, providers, tasks) недоступны для `tenant_B`.
- [x] В `AUTH_MODE=dev` локальный Docker-стек работает из коробки без внешнего IdP.

### AC-3: Cloud-Native модель данных (Zero Local FS & Zero Data Loss)
- [x] Ни один MCP-инструмент и ни один хук не читают и не пишут локальную ФС разработчика.
- [x] `coop_query_context_graph` и `coop_upsert_context_node` полностью работают через PostgreSQL по `(tenant_id, project_id)`.
- [x] При миграции из `mcp_coop_agentic_factory` в `mcp_coop_dynamic_harness` все накопленные данные в PostgreSQL сохраняются полностью.

### AC-4: Глобальный плагин и 5 активных хуков без CLI
- [x] Плагин `mcp-coop` содержит только `plugin.json`, `mcp_config.json` (ключ `"harness"`), `hooks.json`, `hooks/bridge.sh`, `skills/mcp-coop/SKILL.md` — **без `rules/AGENTS.md`** и без вызовов `src/cli/*`.
- [x] Все 5 хуков (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`) доставляют события на сервер и пишутся в `hook_events` с `tenant_id` и `project_id`.
- [x] `PreToolUse` собирает метрики и прогоняет серверные guardrails.
- [x] При недоступном сервере `bridge.sh` возвращает `{}` и `exit 0` в пределах ≤3 секунд.

### AC-5: Агент реально использует MCP
- [x] Поле `instructions` MCP-сервера + `skills/mcp-coop/SKILL.md` + подсказки хуков направляют агента к `coop_get_skill`, `coop_search_memory`, `coop_learn_memory`, `coop_upsert_context_node`.
- [x] Интеграционная проверка подтверждает рабочий цикл: подсказка в `PreInvocation` → вызов `coop_get_skill` → запись урока в `coop_learn_memory` → поиск через `coop_search_memory`.

### AC-6: Платформенные расширения MCP 2+ (Tasks, Elicitation, Apps)
- [x] `coop_run_maintenance` возвращает MCP Task handle, статус трекается в `mcp_tasks`/Redis и поддерживается отмена.
- [x] `coop_propose_harness_edit` и `coop_publish_skill` поддерживают MCP Elicitation с безопасным fallback для клиентов без Elicitation.
- [x] `coop_get_factory_status` и `coop_query_context_graph` отдают метаданные и UI-ресурсы **MCP Apps**.

### AC-7: Регрессия и целостность репозитория
- [x] Архивный CLI (`src/cli/`, `package.json`, `package-lock.json`, `tsconfig.json`, `.context/entities/modules/cli/`) сохранён в репозитории без изменений как legacy-архив и выведен из активного контура.
- [x] `.venv/bin/pytest -q` проходит на 100%, включая 44-кейсовый `tests/evals/skills_routing_golden.jsonl`.
