"""Облачные MCP Resources (`coop://...`, Layer 2: MCP Server).

Реализует 4 ресурса протокола Model Context Protocol без доступа к локальной ФС:
- `coop://factory/status` — диагностика состояния фабрики и БД для текущего тенанта.
- `coop://skills/catalog` — компактный каталог активных навыков и правил Harness.
- `coop://project/{project_id}/context-index` — Markdown-оглавление облачного Контекстного Графа.
- `coop://project/{project_id}/memories/recent` — последние 20 записей долгосрочной памяти проекта.

Примечание по `mcp 2.3.0`:
- Статические ресурсы не объявляют параметр `ctx: Context` (иначе `MCPServer` выбрасывает `ValueError`);
  изоляция по `tenant_id` выполняется через `get_current_auth_context()` (`ContextVar`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import Context, MCPServer

from src.core.config import DEFAULT_TENANT_ID
from src.core.enums import ComponentStatus

if TYPE_CHECKING:
    from src.core.mcp.tools import CoopMCPToolService

RECENT_MEMORIES_LIMIT: int = 20

SELECT_SKILLS_CATALOG_SQL: str = """
SELECT
    slug,
    component_type,
    title,
    description,
    stack_tags,
    metadata,
    version,
    tenant_id
FROM harness_components
WHERE status = $1
  AND tenant_id IN ($2, $3)
ORDER BY (tenant_id = $2) DESC, slug ASC
"""

SELECT_RECENT_MEMORIES_SQL: str = """
SELECT
    id,
    title,
    error_symptom,
    solution,
    scope,
    stack_tags,
    project_id,
    created_at
FROM memories
WHERE tenant_id = $1
  AND ($2::text = '' OR $2 = 'all' OR project_id = $2)
ORDER BY created_at DESC
LIMIT $3
"""


def _parse_metadata_dict(raw_meta: Any) -> dict[str, Any]:
    """Нормализует поле `metadata` (JSONB или строка) в словарь."""
    if isinstance(raw_meta, Mapping):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            loaded = json.loads(raw_meta)
            if isinstance(loaded, Mapping):
                return dict(loaded)
        except ValueError:
            return {}
    return {}


def register_mcp_resources(
    mcp_server: MCPServer,
    service: CoopMCPToolService,
) -> None:
    """Регистрирует 4 облачных ресурса `coop://` в нативном `MCPServer`."""

    @mcp_server.resource(
        "coop://factory/status",
        name="factory-status",
        title="Factory Core Status",
        description="Live health and tenant-scoped counts for PostgreSQL, Redis, EmbeddingClient, and Tier 2 providers.",
        mime_type="application/json",
    )
    async def resource_factory_status() -> str:
        """Возвращает JSON-диагностику состояния ядра фабрики для активного тенанта."""
        status_payload = await service.get_factory_status()
        return json.dumps(status_payload, ensure_ascii=False, indent=2)

    @mcp_server.resource(
        "coop://skills/catalog",
        name="skills-catalog",
        title="Harness Skills Catalog",
        description="Compact catalog of composed Harness skills and rules available to the current tenant.",
        mime_type="application/json",
    )
    async def resource_skills_catalog() -> str:
        """Возвращает компактный JSON-каталог активных навыков и правил тенанта."""
        tenant_id = service.resolve_tenant_id()
        db = service.db
        items: list[dict[str, Any]] = []

        if db is not None and db.is_connected:
            rows = await db.pool.fetch(
                SELECT_SKILLS_CATALOG_SQL,
                ComponentStatus.COMPOSED.value,
                tenant_id,
                DEFAULT_TENANT_ID,
            )
            for row in rows:
                meta = _parse_metadata_dict(row.get("metadata"))
                items.append(
                    {
                        "slug": str(row["slug"]),
                        "component_type": str(row["component_type"]),
                        "title": str(row.get("title") or row["slug"]),
                        "description": str(row.get("description") or ""),
                        "stack_tags": [str(t) for t in (row.get("stack_tags") or [])],
                        "execution_mode": str(meta.get("execution_mode") or ""),
                        "version": int(row.get("version") or 1),
                        "tenant_id": str(row.get("tenant_id") or DEFAULT_TENANT_ID),
                    }
                )
        else:
            from src.core.harness.seed import DEFAULT_HARNESS_SEEDS

            for seed in DEFAULT_HARNESS_SEEDS:
                if seed.status == ComponentStatus.COMPOSED and seed.has_content:
                    items.append(
                        {
                            "slug": seed.slug,
                            "component_type": seed.component_type.value,
                            "title": seed.title,
                            "description": seed.description,
                            "stack_tags": list(seed.stack_tags),
                            "execution_mode": str(seed.metadata.get("execution_mode") or ""),
                            "version": seed.version,
                            "tenant_id": DEFAULT_TENANT_ID,
                        }
                    )

        payload = {
            "tenant_id": tenant_id,
            "count": len(items),
            "skills": items,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @mcp_server.resource(
        "coop://project/{project_id}/context-index",
        name="project-context-index",
        title="Project Context Graph Index",
        description="Markdown table of contents for a project's cloud Context Graph stored in PostgreSQL.",
        mime_type="text/markdown",
    )
    async def resource_project_context_index(project_id: str, ctx: Context) -> str:
        """Рендерит Markdown-оглавление облачного Контекстного Графа проекта без доступа к ФС."""
        _ = ctx
        clean_project = project_id.strip()
        graph_data = await service.query_context_graph(project_id=clean_project)
        nodes = graph_data.get("nodes") or []
        validation = graph_data.get("validation") or {}
        is_valid = bool(validation.get("is_valid", graph_data.get("is_valid", False)))

        lines: list[str] = [
            f"# Cloud Context Graph Index (`{clean_project or 'all'}`)",
            "",
            f"- **Nodes:** {len(nodes)}",
            f"- **Edges:** {len(graph_data.get('edges') or [])}",
            f"- **Valid:** `{is_valid}`",
        ]
        if graph_data.get("error"):
            lines.append(f"- **Note:** {graph_data['error']}")
        lines.append("")

        if not nodes:
            lines.append("_No context graph nodes found for this project and tenant._")
            return "\n".join(lines) + "\n"

        for node in nodes:
            fm = node.get("frontmatter") or {}
            nid = str(fm.get("id") or "")
            name = str(fm.get("name") or nid)
            entity_class = str(fm.get("class") or fm.get("entity_class") or "Module")
            files = [str(f) for f in (fm.get("files") or [])]
            deps = [str(d) for d in (fm.get("depends_on") or [])]
            files_str = ", ".join(f"`{f}`" for f in files) if files else "_none_"
            deps_str = ", ".join(deps) if deps else "_none_"
            lines.append(f"## [[{nid}]] — {name} ({entity_class})")
            lines.append(f"- **Files:** {files_str}")
            lines.append(f"- **Depends on:** {deps_str}")
            lines.append("")

        return "\n".join(lines)

    @mcp_server.resource(
        "coop://project/{project_id}/memories/recent",
        name="project-recent-memories",
        title="Project Recent Memories",
        description="Latest 20 verified error recovery memories for the tenant and project.",
        mime_type="application/json",
    )
    async def resource_project_recent_memories(project_id: str, ctx: Context) -> str:
        """Возвращает последние 20 записей из таблицы `memories` для указанного проекта и тенанта."""
        _ = ctx
        tenant_id = service.resolve_tenant_id()
        clean_project = project_id.strip()
        db = service.db
        memories_list: list[dict[str, Any]] = []

        if db is not None and db.is_connected:
            rows = await db.pool.fetch(
                SELECT_RECENT_MEMORIES_SQL,
                tenant_id,
                clean_project,
                RECENT_MEMORIES_LIMIT,
            )
            for row in rows[:RECENT_MEMORIES_LIMIT]:
                created_at = row.get("created_at")
                memories_list.append(
                    {
                        "id": str(row["id"]) if row.get("id") is not None else "",
                        "title": str(row.get("title") or ""),
                        "error_symptom": str(row.get("error_symptom") or ""),
                        "solution": str(row.get("solution") or ""),
                        "scope": str(row.get("scope") or "global"),
                        "stack_tags": [str(t) for t in (row.get("stack_tags") or [])],
                        "project_id": str(row.get("project_id") or ""),
                        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or ""),
                    }
                )

        payload = {
            "tenant_id": tenant_id,
            "project_id": clean_project,
            "count": len(memories_list),
            "memories": memories_list,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)


__all__ = [
    "RECENT_MEMORIES_LIMIT",
    "SELECT_RECENT_MEMORIES_SQL",
    "SELECT_SKILLS_CATALOG_SQL",
    "register_mcp_resources",
]
