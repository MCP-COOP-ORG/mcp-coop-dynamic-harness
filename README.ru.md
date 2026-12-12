# ⚡ mcp-coop-dynamic-harness

**Язык:** [English](./README.md) | Русский

**MCP-COOP Dynamic Harness** — Cloud-Native платформа динамического контекста, гибридной кросс-проектной памяти и жизненных хуков для ИИ-агентов (**Google Antigravity**, **Claude Code**, **Cursor**, **OpenAI Codex CLI**, **OpenCode CLI**) поверх нативного протокола **MCP 2+ (`2026-07-28`)** и **OAuth 2.1**.

Работает через единый ультра-тонкий глобальный плагин `plugins/mcp-coop/` (без локального CLI, без `rules/AGENTS.md` в репозиториях и без зависимости от локальной файловой системы), хранит знания с изоляцией по `(tenant_id, project_id)` в **PostgreSQL 18 (`pgvector`) + Redis 7** внутри Docker и предоставляет **10 Cloud Tools**, **4 Resources**, **3 Prompts**, **Tasks**, **Elicitation**, **MCP Apps** и **5-фазную шину хуков**.

---

## 🧠 Архитектура (Cloud-Native MCP 2+ & Global Thin Plugin)

```mermaid
flowchart LR
    subgraph Client["Клиентский слой (Antigravity / Claude Code / Cursor)"]
        Plugin["Глобальный плагин plugins/mcp-coop/\n(plugin.json + mcp_config.json [harness]\n+ hooks.json + skills/mcp-coop/SKILL.md)"]
        Bridge["hooks/bridge.sh\n(POSIX sh, fail-open {}, <=3s)"]
        Plugin --> Bridge
    end

    subgraph Core["Docker-ядро mcp-coop-dynamic-harness-core (127.0.0.1:8787)"]
        Auth["Auth & OAuth 2.1\n(RFC 9728 / 8414 / 7591, PKCE S256, AuthContext)"]
        MCP["Native MCPServer (/mcp, 2026-07-28)\n10 Tools | 4 Resources | 3 Prompts | Tasks | Elicitation | MCP Apps"]
        Hooks["Lifecycle Hooks Bus (/api/hooks/*)\nSessionStart | PreInvocation | PreToolUse | PostToolUse | Stop"]
        Engine["Domain Services\nDynamic RAG | DecisionEngine | ContextGraph | Maintenance | Visualizer"]

        Auth --> MCP
        Auth --> Hooks
        MCP --> Engine
        Hooks --> Engine
    end

    subgraph Storage["Изолированное хранилище знаний"]
        PG[("PostgreSQL 18 + pgvector\nmcp_coop_dynamic_harness\n(10 таблиц, tenant_id + project_id)")]
        Redis[("Redis 7 Alpine\n(сессии, счётчики, LangCache, статусы задач)")]
    end

    Plugin -- "Streamable HTTP (Bearer)" --> Auth
    Bridge -- "HTTP POST (Bearer, fail-open)" --> Auth
    Engine --> PG
    Engine --> Redis
```

### Ключевые принципы
1. **Global Thin Plugin (`plugins/mcp-coop/`):** подключается глобально один раз и обслуживает любые репозитории без генерации мусора в Git. Содержит только `plugin.json`, `mcp_config.json` (ключ `"harness"`), `hooks.json`, `hooks/bridge.sh` и компактный триггер `skills/mcp-coop/SKILL.md`.
2. **Лимиты имён MCP-инструментов:** связка плагина `mcp-coop` и ключа `"harness"` даёт максимальное полное имя `mcp_mcp-coop_harness_coop_manage_decision_providers` длиной **51 символ** (с запасом под лимиты Cursor ≤ 60 и OpenAI/Anthropic/Gemini ≤ 64).
3. **3-слойная доставка инструкций (без `rules/AGENTS.md` в плагине):** поле `instructions` в `MCPServer` + компактный `SKILL.md` + точечные подсказки из хуков (`PreInvocation`, `PostToolUse`, `Stop`).
4. **Zero Local FS:** сервер ядра не читает и не пишет локальную ФС разработчика — весь граф контекста (`project_context_nodes`), память (`memories`), сводки `/compact` (`session_compactions`) и компоненты харнеса (`harness_components`) хранятся в PostgreSQL с изоляцией `(tenant_id, project_id)`.

---

## ⚡ Быстрый старт

### 1. Запуск Docker-стека
Поднимите стек из 3 контейнеров (`mcp-coop-dynamic-harness-core`, `mcp-coop-dynamic-harness-postgres`, `mcp-coop-dynamic-harness-redis`):

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

Проверка готовности ядра:
```bash
curl -s http://127.0.0.1:8787/health
# -> {"status": "ok", "service": "mcp-coop-dynamic-harness-core", "mcp_protocol": "2026-07-28", ...}
```

### 2. Подключение глобального плагина `plugins/mcp-coop/`
Скопируйте или симлинкните директорию [`plugins/mcp-coop/`](./plugins/mcp-coop/) в глобальный каталог плагинов вашего агента (например, `~/.gemini/config/plugins/mcp-coop/` для Antigravity) и убедитесь, что `plugins/mcp-coop/hooks/bridge.sh` имеет права `+x`.

Настройки окружения для `hooks/bridge.sh` (опционально):
* `MCP_COOP_URL` — адрес ядра (по умолчанию `http://127.0.0.1:8787`).
* `MCP_COOP_TOKEN` — Bearer-токен для облачного режима `AUTH_MODE=oauth`.
* `MCP_COOP_PROJECT_ID` — явный логический slug проекта (если не задан, выводится на сервере из payload).

---

## 🔐 Авторизация (`AUTH_MODE=dev` vs `AUTH_MODE=oauth`)

| Режим | Назначение | Поведение middleware и эндпоинтов |
| :--- | :--- | :--- |
| **`AUTH_MODE=dev`** *(по умолчанию локально)* | Локальный Docker на `127.0.0.1:8787` | Пропускает запросы без токена с `AuthContext(tenant_id="default", user_id="local-dev")`; поддерживает `X-Tenant-ID` для локальной отладки изоляции. |
| **`AUTH_MODE=oauth`** *(облачный продакшен)* | Публичный HTTPS-инстанс за reverse proxy | Требует валидный JWT `Authorization: Bearer <token>` на `/mcp` и `/api/hooks/*`; при отсутствии возвращает `401` + `WWW-Authenticate: Bearer resource_metadata="..."`. Требует криптостойкий `JWT_SECRET` (≥32 байт) и `PUBLIC_BASE_URL`. |

**Реализованные стандарты OAuth 2.1:**
* `GET /.well-known/oauth-protected-resource` и `/.well-known/oauth-protected-resource/mcp` (RFC 9728).
* `GET /.well-known/oauth-authorization-server` (RFC 8414).
* `POST /oauth/register` — Dynamic Client Registration (RFC 7591).
* `GET/POST /oauth/authorize` — Authorization Code с обязательным PKCE `S256`.
* `POST /oauth/token` — обмен `authorization_code` и ротируемого `refresh_token` на JWT (`HS256`).

---

## 🔌 Поверхность MCP 2+ (`http://127.0.0.1:8787/mcp`)

### 10 Cloud Tools
Все инструменты изолированы по `tenant_id` из `AuthContext` и принимают логический `project_id`:

| № | Инструмент | Тип | Расширение MCP 2+ | Назначение |
| :- | :--- | :--- | :--- | :--- |
| 1 | `coop_search_memory` | Read | — | 3-way гибридный поиск (`pgvector` + `tsvector` + `pg_trgm`) по `memories` и `session_compactions`. |
| 2 | `coop_learn_memory` | Write | — | Сохранение проверенного симптома и решения ошибки с векторизацией. |
| 3 | `coop_get_skill` | Read | — | Загрузка полного Markdown-контента скилла по `slug` (Progressive Disclosure). |
| 4 | `coop_propose_harness_edit` | Write | **Elicitation** | Предложение и валидация (`Propose -> Probe -> Compose`) правила/guardrail/скрипта. |
| 5 | `coop_publish_skill` | Write | **Elicitation** | Публикация нового скилла с RU/EN SEO `keywords` и авто-векторизацией. |
| 6 | `coop_query_context_graph` | Read | **MCP Apps** | Извлечение подграфа знаний из PostgreSQL по `(tenant_id, project_id, node_id, depth)`. |
| 7 | `coop_upsert_context_node` | Write | — | Создание/обновление узла графа в `project_context_nodes` с валидацией DAG. |
| 8 | `coop_get_factory_status` | Read | **MCP Apps** | Статус PostgreSQL, Redis, эмбеддингов, провайдеров Tier 2 и метрик *(имя сохранено для совместимости)*. |
| 9 | `coop_manage_decision_providers` | Write | — | Просмотр, приоритеты и сброс Circuit Breaker провайдеров тенанта (без утечки ключей). |
| 10 | `coop_run_maintenance` | Write | **Tasks** | Асинхронная дистилляция, очистка старых событий и backfill эмбеддингов. |

### 4 Resources (`coop://`)
* `coop://factory/status` — текущее состояние платформы и счётчики таблиц *(URI сохранён для совместимости)*.
* `coop://skills/catalog` — каталог доступных скиллов с SEO-тегами.
* `coop://project/{project_id}/context-index` — облачный индекс контекстного графа проекта.
* `coop://project/{project_id}/memories/recent` — последние зафиксированные уроки проекта.

### 3 Prompts и Платформенные расширения
* **Prompts:** `record-lesson`, `audit-harness`, `plan-with-context`.
* **MCP Tasks (`io.modelcontextprotocol/tasks`):** асинхронное выполнение `coop_run_maintenance` с `tasks/get`, `tasks/list`, `tasks/result`, `tasks/cancel` и хранением в `mcp_tasks` + Redis.
* **MCP Elicitation:** двухпротокольное подтверждение (MCP `2026-07-28` `InputRequiredResult` и `2025-*` `ctx.elicit()`) со структурированным fallback `confirmation_required`.
* **MCP Apps (`ui://mcp-coop/*`):** self-contained HTML-виджеты `ui://mcp-coop/status` и `ui://mcp-coop/context-graph` без внешних CDN.

---

## 🪝 5 Cloud Hooks (`/api/hooks/*`)

Все фазы доставляются через [`plugins/mcp-coop/hooks/bridge.sh`](./plugins/mcp-coop/hooks/bridge.sh) с таймаутом ≤ 3с и строгим **fail-open** (`{}` + `exit 0`):

1. **`SessionStart` (`/api/hooks/session-start`):** загружает облачный индекс из `project_context_nodes`, проверяет необходимость 7-day maintenance и инициализирует сессию в Redis.
2. **`PreInvocation` (`/api/hooks/pre-invocation`):** выполняет двухступенчатый Progressive Disclosure (`Dynamic RAG` + SEO `keywords`), Error Recovery RAG, Post-Compact Re-Hydration и подсказки `coop_get_skill`.
3. **`PreToolUse` (`/api/hooks/pre-tool-use`):** классифицирует намерение и риск (`intent_category`, `risk_level`), считает частоту вызовов в Redis (`tool_freq`), применяет серверные guardrails и защиту чувствительных путей.
4. **`PostToolUse` (`/api/hooks/post-tool-use`):** детектирует сбои (включая non-zero exit codes), фиксирует `MemoryPromotionCandidate` при восстановлении после ошибки и обновляет телеметрию.
5. **`Stop` (`/api/hooks/stop`):** напоминает зафиксировать решённую ошибку через `coop_learn_memory` и обновить облачный граф через `coop_upsert_context_node`.

---

## 🔍 Диагностика Docker, PostgreSQL и Redis

> **Важно:** в `psql` используйте флаг `-P pager=off`, чтобы вывод таблиц печатался сразу без интерактивного пейджера.

```bash
# 1. Проверить зарегистрированные проекты и тенанты в PostgreSQL
docker exec -it mcp-coop-dynamic-harness-postgres psql -U mcp_coop -d mcp_coop_dynamic_harness -P pager=off \
  -c "SELECT tenant_id, project_slug, agent_type, stack_tags FROM projects;"

# 2. Проверить компоненты в harness_components
docker exec -it mcp-coop-dynamic-harness-postgres psql -U mcp_coop -d mcp_coop_dynamic_harness -P pager=off \
  -c "SELECT slug, component_type, scope, stack_tags, usage_count, status FROM harness_components;"

# 3. Проверить последние события хуков
docker exec -it mcp-coop-dynamic-harness-postgres psql -U mcp_coop -d mcp_coop_dynamic_harness -P pager=off \
  -c "SELECT id, tenant_id, project_id, event_type, tool_name, decision, created_at FROM hook_events ORDER BY id DESC LIMIT 10;"

# 4. Проверить активные ключи в Redis
docker exec -it mcp-coop-dynamic-harness-redis redis-cli KEYS "*"
```

Интерактивный визуализатор графа и телеметрии доступен по адресу **`http://127.0.0.1:8787/ui`**.

---

## 📄 Документация и спецификации (Spec-Driven)

* [**`specs/006-cloud-native-mcp2-platform.md`**](./specs/006-cloud-native-mcp2-platform.md) — Актуальная мастер-спецификация Cloud-Native MCP 2+ платформы, OAuth 2.1, 10 Tools, 4 Resources, 3 Prompts, Tasks/Elicitation/Apps и тонкого плагина `mcp-coop`.
* [**`specs/005-smart-tag-routing-pre-invocation.md`**](./specs/005-smart-tag-routing-pre-invocation.md) — Спецификация SEO-роутинга компонентов и Progressive Disclosure в `PreInvocation`.
* [**`specs/001-mcp-coop-agentic-factory-v1.md`**](./specs/001-mcp-coop-agentic-factory-v1.md) и [**`specs/004-e2e-test-suite.md`**](./specs/004-e2e-test-suite.md) — Исторические спецификации ранних версий (архив).
* [**`.context/index.md`**](./.context/index.md) — Точка входа в живой граф знаний репозитория (`Graph-as-Code`).
