---
type: Entity
class: Decision
id: adr-004-cloud-native-mcp2-and-thin-plugin
name: "ADR-004: Переход на Cloud-Native Remote MCP 2+, OAuth 2.1 и Глобальный Тонкий Плагин (отказ от CLI)"
status: Active
stack: [python, fastapi, fastmcp, mcp, oauth, docker, postgresql, redis]
files:
  - specs/006-cloud-native-mcp2-platform.md
  - plugins/mcp-coop/plugin.json
  - plugins/mcp-coop/mcp_config.json
  - plugins/mcp-coop/hooks/bridge.sh
  - src/core/mcp/server.py
  - src/core/auth/middleware.py
depends_on:
  - "[[adr-001-clean-host-global-docker]]"
  - "[[adr-002-harness2-evolution-loop]]"
implements: []
governed_by: []
---

# ADR-004: Переход на Cloud-Native Remote MCP 2+, OAuth 2.1 и Глобальный Тонкий Плагин (`adr-004-cloud-native-mcp2-and-thin-plugin`)

> **Статус:** Active  
> **Связанные узлы:** `[[adr-001-clean-host-global-docker]]`, `[[adr-002-harness2-evolution-loop]]`, `[[mod-python-core]]`, `[[mod-thin-plugin]]`, `[[mod-docker-stack]]`, `[[contract-mcp-and-http-api]]`, `[[contract-lifecycle-hooks]]`, `[[contract-storage-schema]]`

---

## 1. Контекст и постановка проблемы

Первая версия платформы (`mcp-coop-agentic-factory`) опиралась на локальный CLI-инжектор (`src/cli/`), материализацию файлов (`.agents/`, `AGENTS.md`) внутри каждого репозитория и ручной JSON-RPC обработчик `/mcp` (`2025-03-26`) без авторизации и изоляции тенантов. Это создавало три ограничения:
1. Засорение целевых репозиториев и необходимость запускать `cli init` / `sync` для каждого проекта.
2. Зависимость MCP-инструментов и хуков от локальной файловой системы хоста (невозможность облачного хостинга).
3. Превышение лимитов длины составных имён MCP-инструментов и отсутствие нативных возможностей MCP 2+ (`Tasks`, `Elicitation`, `MCP Apps`, `Resources`, `Prompts`, `OAuth 2.1`).

---

## 2. Принятое архитектурное решение

Платформа переведена на архитектуру **`mcp-coop-dynamic-harness` (Cloud-Native MCP 2+)**:

1. **Нативный MCP 2+ (`mcp>=2.3.0`, протокол `2026-07-28`, Stateless Streamable HTTP):**
   * Ручной JSON-RPC роутер полностью заменён на `MCPServer` (`stateless_http=True`, `json_response=True`) в `[[mod-python-core]]` с 10 Cloud Tools, 4 `coop://` Resources, 3 Prompts, `TasksExtension`, двухпротокольной `Elicitation` и self-contained `MCP Apps` (`ui://mcp-coop/*`).
2. **OAuth 2.1 и мультитенантность `(tenant_id, project_id)`:**
   * Внедрён `AuthMiddleware` (`AUTH_MODE=dev` локально, `AUTH_MODE=oauth` в облаке), Discovery `/.well-known/oauth-protected-resource` (RFC 9728), `/.well-known/oauth-authorization-server` (RFC 8414), DCR `/oauth/register` (RFC 7591) и PKCE `S256` (`/oauth/authorize`, `/oauth/token`).
   * Все 7 доменных таблиц и 3 новые таблицы (`oauth_clients`, `oauth_tokens`, `mcp_tasks`) в `[[contract-storage-schema]]` изолированы по `tenant_id` / `project_id`.
3. **Zero Local FS & Глобальный тонкий плагин `[[mod-thin-plugin]]`:**
   * Сервер ядра не читает и не пишет локальную ФС разработчика: граф контекста хранится и валидируется в PostgreSQL (`project_context_nodes`).
   * Вместо CLI используется один глобальный плагин `plugins/mcp-coop/` с 15-строчным fail-open `hooks/bridge.sh` и 3-слойной доставкой инструкций без `rules/AGENTS.md`.
4. **Короткое каноническое именование и перевод CLI в архив:**
   * Платформа переименована в `mcp-coop-dynamic-harness`, ключ в `mcp_config.json` сокращён до `"harness"` (макс. полное имя инструмента `mcp_mcp-coop_harness_coop_manage_decision_providers` = 51 символ ≤ 60).
   * Устаревший локальный CLI (`src/cli/`, `package.json`, `package-lock.json`, `tsconfig.json`, `.context/entities/modules/cli/`) выведен из активного рабочего контура и сохранён в репозитории как архивный legacy-слой.

---

## 3. Последствия и обратная совместимость

* Имя инструмента `coop_get_factory_status` и URI ресурса `coop://factory/status` сохранены без переименования для обратной совместимости клиентов и тестов.
* Для локальной работы достаточно `docker compose -f docker/docker-compose.yml up -d --build` и глобального подключения `plugins/mcp-coop/`.

## Логи контекста (AI Traces)
- 2026-12-12: Зафиксировано архитектурное решение `adr-004-cloud-native-mcp2-and-thin-plugin` по итогам реализации Cloud-Native MCP 2+ платформы (`specs/006-cloud-native-mcp2-platform.md`) и ребрендинга в `mcp-coop-dynamic-harness`.
