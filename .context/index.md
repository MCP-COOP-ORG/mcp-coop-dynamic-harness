---
type: GraphIndex
version: "2026.2"
project: mcp-coop-dynamic-harness
updated_at: "2026-12-12"
---

# Карта Контекстного Графа (`index.md`)

> **Точка входа для ИИ-агента:** этот файл — живая карта реально существующих артефактов и узлов проекта `mcp-coop-dynamic-harness`. Узлы в `.context/entities/` добавляются строго по факту создания реальных файлов кода и контрактов.

---

## 0. Базовые документы и спецификации репозитория (Active)

* [`seeds/harness-seed.json`](../seeds/harness-seed.json) — Единый декларативный источник истины (`Single Source of Truth`) для 5 профилей ИИ-агентов, компонентов `Harness` (универсальные правила, динамические семантические скиллы/правила, включая `swift`, `swiftui`, `macos`, и технологические стабы) и сигнатур детектора стека (`detectors`).
* [`seeds/prompts-config.json`](../seeds/prompts-config.json) — Единый реестр системных промптов компилятора, шаблонов сообщений хуков, подсказок Progressive Disclosure RAG, 5 доменов `DecisionEngine` Tier 2 и микро-агентов `AntigravitySDKService`.
* [`README.md`](../README.md) — Обзор Cloud-Native MCP 2+ платформы `mcp-coop-dynamic-harness`, быстрый старт Docker-стека и подключение тонкого плагина `plugins/mcp-coop/`.
* [`.context/schema.md`](./schema.md) — Формальная онтология и правила валидации графа (`Graph-as-Code`, классы `Module | Contract | Decision`, рёбра `nx.DiGraph`, инварианты `No Phantom Nodes` и `No Broken Links`).
* [`specs/`](../specs/) — Директория архитектурных спецификаций проекта: актуальная Cloud-Native MCP 2+ спецификация [`specs/006-cloud-native-mcp2-platform.md`](../specs/006-cloud-native-mcp2-platform.md), SEO-роутинг компонентов [`specs/005-smart-tag-routing-pre-invocation.md`](../specs/005-smart-tag-routing-pre-invocation.md) и исторические документы ([`specs/001-mcp-coop-agentic-factory-v1.md`](../specs/001-mcp-coop-agentic-factory-v1.md), [`specs/004-e2e-test-suite.md`](../specs/004-e2e-test-suite.md)).

---

## 1. Архитектурные модули (`.context/entities/modules/`)

* **[[mod-thin-plugin]]** ([`entities/modules/mod-thin-plugin.md`](./entities/modules/mod-thin-plugin.md)) — Глобальный тонкий плагин `plugins/mcp-coop/` (`.agents/plugins/mcp-coop/`): манифест `plugin.json`, конфигурация MCP `"harness"` в `mcp_config.json` (длина полного имени инструмента ≤ 51 символа), `hooks.json`, fail-open мост `hooks/bridge.sh` и компактный триггер `skills/mcp-coop/SKILL.md` без `rules/AGENTS.md`.
* **[[mod-python-core]]** ([`entities/modules/mod-python-core.md`](./entities/modules/mod-python-core.md)) — Каркас глобального Python 3.12 ядра (`mcp-coop-dynamic-harness-core`): мультитенантный OAuth 2.1 шлюз (`src/core/auth/*`, `src/core/api/routes_oauth.py`), слои хранения PostgreSQL + Redis + `CompactionArchiveStore`, движок Контекстного Графа, компилятор `HarnessCompiler`, двухступенчатый Progressive Disclosure `dynamic_rag.py`, `HarnessConsolidator`, `HookScriptDispatcher`, `DecisionEngine`, `EmbeddingClient`, `AntigravitySDKService`, телеметрия и метрики `PreToolUse` (`src/core/telemetry.py`), визуализатор (`src/core/visualizer/*`, `src/core/ui/*`), нативный шлюз `MCPServer` (`2026-07-28`, `/mcp`, 10 Tools, 4 Resources, 3 Prompts, Tasks, Elicitation, MCP Apps) и облачные 5-фазные хуки (`src/core/api/routes_hooks.py`).
* **[[mod-docker-stack]]** ([`entities/modules/mod-docker-stack.md`](./entities/modules/mod-docker-stack.md)) — Инфраструктурный Docker Compose стек (`mcp-coop-dynamic-harness-core`, `mcp-coop-dynamic-harness-postgres` `pgvector:pg18`, `mcp-coop-dynamic-harness-redis` `redis:7-alpine`) с переменными `AUTH_MODE`, `JWT_SECRET`, `PUBLIC_BASE_URL`, `MCP_ALLOWED_HOSTS` и правилами исключений: `.gitignore`, `.dockerignore`, `docker/Dockerfile`, `docker/docker-compose.yml`.
* **[[mod-context-hooks]]** ([`entities/modules/mod-context-hooks.md`](./entities/modules/mod-context-hooks.md)) — *(Deprecated / Мигрирован в `mod-python-core`)* Базовые скрипты контроля и авто-инъекции графа `.context/` (`inject-context-map`, `track-file-changes`, `enforce-context-sync`), перенесённые в таблицу `harness_components` PostgreSQL (`ComponentType.SCRIPT`) под управление `HookScriptDispatcher`.

*(Примечание: архивный локальный CLI в `src/cli/` и его legacy-узлы в `.context/entities/modules/cli/` сохранены в репозитории как архив, но выведены из активного контура в пользу `[[mod-thin-plugin]]`.)*

## 2. Контракты и интерфейсы (`.context/entities/contracts/`)

* **[[contract-storage-schema]]** ([`entities/contracts/contract-storage-schema.md`](./entities/contracts/contract-storage-schema.md)) — Схема 10 таблиц PostgreSQL 18 (7 расширенных таблиц с `tenant_id`, `project_id`/`project_slug` + `oauth_clients`, `oauth_tokens`, `mcp_tasks`), индексы `pgvector` HNSW + `tsvector` + `pg_trgm` и контуры оперативной памяти Redis 7 (включая изоляцию тенантов и счётчик частоты инструментов `tool_freq`).
* **[[contract-lifecycle-hooks]]** ([`entities/contracts/contract-lifecycle-hooks.md`](./entities/contracts/contract-lifecycle-hooks.md)) — Контракт входов/выходов 5 облачных хуков (`SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `Stop`), доставки через `plugins/mcp-coop/hooks/bridge.sh` (`X-MCP-Coop-Client: thin-plugin`), классификации/guardrails `PreToolUse`, матрицы трансляции 3 диалектов, Progressive Disclosure с подсказками `coop_*` и облачной ре-гидратации из `project_context_nodes`.
* **[[contract-mcp-and-http-api]]** ([`entities/contracts/contract-mcp-and-http-api.md`](./entities/contracts/contract-mcp-and-http-api.md)) — Контракт нативного шлюза `MCPServer` (`2026-07-28`, Stateless Streamable HTTP `/mcp`, 10 Tools, 4 Resources, 3 Prompts, Tasks, Elicitation, MCP Apps), OAuth 2.1 Discovery/PKCE эндпоинтов (`/.well-known/*`, `/oauth/*`) и управляющих REST API эндпоинтов `FastAPI`.

## 3. Архитектурные решения (`.context/entities/decisions/`)

* **[[adr-001-clean-host-global-docker]]** ([`entities/decisions/adr-001-clean-host-global-docker.md`](./entities/decisions/adr-001-clean-host-global-docker.md)) — Чистая хост-машина и изолированное глобальное Docker-ядро без локальных ML-весов (`PyTorch`/`CUDA`) с автономным фолбэком на `tsvector + pg_trgm`.
* **[[adr-002-harness2-evolution-loop]]** ([`entities/decisions/adr-002-harness2-evolution-loop.md`](./entities/decisions/adr-002-harness2-evolution-loop.md)) — Эволюция окружения агента по методологии `Harness` (8 компонентов, `invariant` vs `domain-specific`, стейт-машина `Propose -> Probe -> Compose`) и декаплированная шина хуков `HookScriptDispatcher`.
* **[[adr-003-isolated-antigravity-sdk-tier]]** ([`entities/decisions/adr-003-isolated-antigravity-sdk-tier.md`](./entities/decisions/adr-003-isolated-antigravity-sdk-tier.md)) — Модульная изоляция `google-antigravity` SDK во втором контуре микро-агентов (`src/core/services/antigravity/`), строгий гейтинг для `AgentType.ANTIGRAVITY` и защита песочницы `/tmp` от симлинков и Prompt Injection.
* **[[adr-004-cloud-native-mcp2-and-thin-plugin]]** ([`entities/decisions/adr-004-cloud-native-mcp2-and-thin-plugin.md`](./entities/decisions/adr-004-cloud-native-mcp2-and-thin-plugin.md)) — Переход на Cloud-Native Remote MCP 2+ (`2026-07-28`), OAuth 2.1, мультитенантную изоляцию `(tenant_id, project_id)`, глобальный тонкий плагин `plugins/mcp-coop/` с ключом `"harness"` (≤ 51 симв.) и перевод CLI в архивный legacy-слой.
