"""Пакет облачного MCP-шлюза (`MCPServer` Stateless Streamable HTTP `/mcp`, Layer 2).

Экспортирует прикладной сервис 10 инструментов `CoopMCPToolService`, регистраторы
ресурсов (`register_mcp_resources`) и промптов (`register_mcp_prompts`), расширения
MCP 2+ (`TasksExtension`, `TaskManager`, `resolve_harness_confirmation`, `build_mcp_apps_extension`),
а также транспортный адаптер `CoopMCPGateway` с семантическими аннотациями `TOOL_ANNOTATIONS`.
"""

from __future__ import annotations

from src.core.mcp.apps import (
    ANTIGRAVITY_UI_META_KEY,
    APP_MIME_TYPE,
    TOOL_CONTEXT_GRAPH_ENTRYPOINTS,
    TOOL_STATUS_ENTRYPOINTS,
    UI_CONTEXT_GRAPH_URI,
    UI_STATUS_URI,
    build_mcp_apps_extension,
    render_context_graph_app_html,
    render_status_app_html,
)
from src.core.mcp.elicitation import (
    ConfirmationDecision,
    HarnessConfirmationSchema,
    build_confirmation_fallback_payload,
    resolve_harness_confirmation,
)
from src.core.mcp.prompts import register_mcp_prompts
from src.core.mcp.resources import register_mcp_resources
from src.core.mcp.server import (
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_INSTRUCTIONS,
    MCP_SERVER_NAME,
    MCP_SERVER_TITLE,
    TOOL_ANNOTATIONS,
    TOOL_DESCRIPTIONS,
    CoopMCPGateway,
)
from src.core.mcp.tasks import (
    DEFAULT_TASK_POLL_INTERVAL_MS,
    DEFAULT_TASK_TTL_MS,
    TASKS_EXTENSION_ID,
    TaskManager,
    TasksExtension,
)
from src.core.mcp.tools import (
    DEFAULT_PROJECT_SLUG,
    PROVIDER_ACTION_LIST,
    PROVIDER_ACTION_UPDATE,
    UPSERT_HARNESS_COMPONENT_SQL,
    CoopMCPToolService,
)

__all__ = [
    "ANTIGRAVITY_UI_META_KEY",
    "APP_MIME_TYPE",
    "DEFAULT_PROJECT_SLUG",
    "DEFAULT_TASK_POLL_INTERVAL_MS",
    "DEFAULT_TASK_TTL_MS",
    "MCP_PROTOCOL_VERSION",
    "MCP_SERVER_INSTRUCTIONS",
    "MCP_SERVER_NAME",
    "MCP_SERVER_TITLE",
    "PROVIDER_ACTION_LIST",
    "PROVIDER_ACTION_UPDATE",
    "TASKS_EXTENSION_ID",
    "TOOL_ANNOTATIONS",
    "TOOL_CONTEXT_GRAPH_ENTRYPOINTS",
    "TOOL_DESCRIPTIONS",
    "TOOL_STATUS_ENTRYPOINTS",
    "UI_CONTEXT_GRAPH_URI",
    "UI_STATUS_URI",
    "UPSERT_HARNESS_COMPONENT_SQL",
    "ConfirmationDecision",
    "CoopMCPGateway",
    "CoopMCPToolService",
    "HarnessConfirmationSchema",
    "TaskManager",
    "TasksExtension",
    "build_confirmation_fallback_payload",
    "build_mcp_apps_extension",
    "register_mcp_prompts",
    "register_mcp_resources",
    "render_context_graph_app_html",
    "render_status_app_html",
    "resolve_harness_confirmation",
]
