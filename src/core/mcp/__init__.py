"""Пакет облачного MCP-шлюза (`MCPServer` Stateless Streamable HTTP `/mcp`, Layer 2).

Экспортирует прикладной сервис 10 инструментов `CoopMCPToolService`, регистраторы
ресурсов (`register_mcp_resources`) и промптов (`register_mcp_prompts`), а также
транспортный адаптер `CoopMCPGateway` с семантическими аннотациями `TOOL_ANNOTATIONS`.
"""

from __future__ import annotations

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
from src.core.mcp.tools import (
    DEFAULT_PROJECT_SLUG,
    PROVIDER_ACTION_LIST,
    PROVIDER_ACTION_UPDATE,
    UPSERT_HARNESS_COMPONENT_SQL,
    CoopMCPToolService,
)

__all__ = [
    "DEFAULT_PROJECT_SLUG",
    "MCP_PROTOCOL_VERSION",
    "MCP_SERVER_INSTRUCTIONS",
    "MCP_SERVER_NAME",
    "MCP_SERVER_TITLE",
    "PROVIDER_ACTION_LIST",
    "PROVIDER_ACTION_UPDATE",
    "TOOL_ANNOTATIONS",
    "TOOL_DESCRIPTIONS",
    "UPSERT_HARNESS_COMPONENT_SQL",
    "CoopMCPGateway",
    "CoopMCPToolService",
    "register_mcp_prompts",
    "register_mcp_resources",
]
