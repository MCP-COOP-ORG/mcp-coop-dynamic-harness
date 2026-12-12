---
type: Entity
class: Module
id: mod-thin-plugin
name: Глобальный тонкий плагин mcp-coop (MCP 2+ + 5 Cloud Hooks без rules/AGENTS.md)
status: Active
stack: [mcp, shell, json, markdown]
files:
  - plugins/mcp-coop/plugin.json
  - plugins/mcp-coop/mcp_config.json
  - plugins/mcp-coop/hooks.json
  - plugins/mcp-coop/hooks/bridge.sh
  - plugins/mcp-coop/skills/mcp-coop/SKILL.md
  - .agents/plugins/mcp-coop/plugin.json
  - .agents/plugins/mcp-coop/mcp_config.json
  - .agents/plugins/mcp-coop/hooks.json
  - .agents/plugins/mcp-coop/hooks/bridge.sh
  - .agents/plugins/mcp-coop/skills/mcp-coop/SKILL.md
depends_on:
  - "[[mod-python-core]]"
implements:
  - "[[contract-lifecycle-hooks]]"
  - "[[contract-mcp-and-http-api]]"
governed_by:
  - "[[adr-004-cloud-native-mcp2-and-thin-plugin]]"
---

# Глобальный тонкий плагин `mcp-coop` (`mod-thin-plugin`)

Эталонный глобальный тонкий коннектор платформы `mcp-coop-dynamic-harness` (директория `plugins/mcp-coop/` и байтово-идентичная копия `.agents/plugins/mcp-coop/`), полностью заменяющий архивный локальный CLI. Подключается один раз глобально и работает во всех репозиториях без материализации файлов в целевых проектах.

## Состав и архитектурные инварианты

1. **`plugin.json`**: манифест плагина (`name: "mcp-coop"`, `displayName: "MCP-COOP Dynamic Harness"`, `version: "0.2.0"`).
2. **`mcp_config.json`**: подключение к Streamable HTTP эндпоинту `/mcp` под коротким ключом `"harness"` (обеспечивает длину полных имён инструментов `mcp_mcp-coop_harness_<tool>` ≤ 51 символа при лимите Cursor ≤ 60 и LLM API ≤ 64).
3. **`hooks.json` и `hooks/bridge.sh`**: все 5 фаз жизненных хуков (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`) вызывают `./hooks/bridge.sh <phase>`. POSIX-скрипт `bridge.sh` передаёт `X-MCP-Coop-Client: thin-plugin`, опциональный `X-MCP-Coop-Project` (`MCP_COOP_PROJECT_ID`) и `Authorization: Bearer` (`MCP_COOP_TOKEN`) с жёстким таймаутом (`--connect-timeout 1 --max-time 3`) и строгим **fail-open** фолбэком (`{}` + `exit 0`).
4. **3-слойная доставка инструкций (строго без `rules/AGENTS.md`):**
   - `MCPServer(instructions=...)` на стороне [[mod-python-core]];
   - компактный триггер `skills/mcp-coop/SKILL.md` (паттерн `context7`, ~50 токенов в индексе);
   - точечные подсказки `coop_get_skill`, `coop_search_memory`, `coop_learn_memory`, `coop_upsert_context_node` из облачных хуков (`PreInvocation`, `PostToolUse`, `Stop`).

## Логи контекста (AI Traces)
- 2026-12-12: Создан эталонный глобальный тонкий плагин `plugins/mcp-coop/` (и синхронная копия `.agents/plugins/mcp-coop/`), удалены `rules/AGENTS.md` и `skills/coop-orchestrator/`.
- 2026-12-12: В ходе ребрендинга в `mcp-coop-dynamic-harness` обновлён `displayName` в `plugin.json` и переименован ключ MCP-сервера в `mcp_config.json` с `"harness-factory"` на `"harness"` (макс. длина имени инструмента 51 символ).
