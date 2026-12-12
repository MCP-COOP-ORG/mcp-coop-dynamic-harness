"""Нативный транспортный шлюз `MCPServer` (`mcp>=2.3.0`, Stateless Streamable HTTP `/mcp`, Layer 2).

Обеспечивает:
- Декларацию 10 облачных инструментов `MCPToolName` с семантическими аннотациями `ToolAnnotations`
  и автоматической генерацией схем из типизированных `Annotated[..., Field(description=...)]` сигнатур.
- Регистрацию 4 облачных ресурсов `coop://...` (`resources.py`) и 3 промптов (`prompts.py`).
- Нативный Stateless Streamable HTTP транспорт (`StreamableHTTPASGIApp`) через Starlette `Route("/mcp")`
  с поддержкой `2025-03-26` и `2026-07-28` (`server/discover`), непустым `instructions` и
  конфигурируемой защитой DNS rebinding (`TransportSecuritySettings`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI
from mcp.server.apps import Apps
from mcp.server.extension import Extension
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, InputRequiredResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.routing import Route

from src.core import __version__
from src.core.config import CoreSettings, get_settings
from src.core.enums import ComponentType, ContextEntityStatus, MCPToolName, ScopeType
from src.core.graph.context_graph import DEFAULT_SUBGRAPH_DEPTH
from src.core.harness.compiler import MCP_HTTP_PATH
from src.core.mcp.apps import (
    TOOL_CONTEXT_GRAPH_ENTRYPOINTS,
    TOOL_STATUS_ENTRYPOINTS,
    UI_CONTEXT_GRAPH_URI,
    UI_STATUS_URI,
    build_mcp_apps_extension,
    serialize_tool_json,
)
from src.core.mcp.elicitation import (
    CONFIRMATION_STATUS_CANCELLED,
    resolve_harness_confirmation,
)
from src.core.mcp.prompts import register_mcp_prompts
from src.core.mcp.resources import register_mcp_resources
from src.core.mcp.tasks import TaskManager, TasksExtension
from src.core.mcp.tools import (
    DEFAULT_PROJECT_SLUG,
    DEFAULT_SEARCH_MEMORY_LIMIT,
    PROVIDER_ACTION_LIST,
    CoopMCPToolService,
)
from src.core.services.maintenance import DEFAULT_HOOK_RETENTION_DAYS

logger = logging.getLogger("mcp_coop.core.mcp.server")

MCP_SERVER_NAME: str = "mcp-coop-agentic-factory"
MCP_SERVER_TITLE: str = "MCP-COOP Agentic Factory"
MCP_PROTOCOL_VERSION: str = "2026-07-28"
LOCALHOST_BIND_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
LOCALHOST_ALLOWED_PATTERNS: list[str] = ["127.0.0.1:*", "localhost:*", "[::1]:*"]

MCP_SERVER_INSTRUCTIONS: str = (
    "MCP-COOP Agentic Factory cloud server instructions:\n"
    "1. When a hook injects `[Available Skill Hint]: <slug>`, call `coop_get_skill(slug)` to load full skill instructions.\n"
    "2. Before debugging or planning, search prior fixes and session summaries via `coop_search_memory` and read `coop://project/{project_id}/context-index`.\n"
    "3. After fixing a non-trivial bug, persist the verified lesson via `coop_learn_memory`; after architectural changes, update the cloud Context Graph via `coop_upsert_context_node`.\n"
    "4. Pass a logical `project_id` slug when scoping project operations; `tenant_id` is resolved automatically from server auth context."
)

TOOL_ANNOTATIONS: dict[MCPToolName, dict[str, Any]] = {
    MCPToolName.SEARCH_MEMORY: {
        "title": "Search Factory Hybrid Memory",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.LEARN_MEMORY: {
        "title": "Record Error Solution to Long-Term Memory",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    MCPToolName.GET_SKILL: {
        "title": "Get Full Harness Skill or Rule Instructions",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.PROPOSE_HARNESS_EDIT: {
        "title": "Propose & Probe Harness Rule/Guardrail",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.PUBLISH_SKILL: {
        "title": "Publish Reusable Agent Skill (SKILL.md)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.QUERY_CONTEXT_GRAPH: {
        "title": "Query Cloud Context Graph Subgraph",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.UPSERT_CONTEXT_NODE: {
        "title": "Upsert & Validate Cloud Context Graph Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.GET_FACTORY_STATUS: {
        "title": "Get Factory Core & Cloud Context Status",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.MANAGE_DECISION_PROVIDERS: {
        "title": "Manage Tier 2 Decision API Providers",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    MCPToolName.RUN_MAINTENANCE: {
        "title": "Run Deterministic Database Maintenance",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}

TOOL_DESCRIPTIONS: dict[MCPToolName, str] = {
    MCPToolName.SEARCH_MEMORY: (
        "Search long-term error recovery memories and optional post-compaction session summaries using 3-way hybrid ranking (pgvector + tsvector + pg_trgm)."
    ),
    MCPToolName.LEARN_MEMORY: (
        "Store a verified error symptom and solution into tenant-isolated PostgreSQL long-term memory with vectorization."
    ),
    MCPToolName.GET_SKILL: (
        "Retrieve full Markdown instructions and optional helper scripts for an active Harness skill or rule by slug."
    ),
    MCPToolName.PROPOSE_HARNESS_EDIT: (
        "Propose and evaluate a Harness component (system_prompt, guardrail, tool_guidance, subagent, skill) via Propose -> Probe -> Compose."
    ),
    MCPToolName.PUBLISH_SKILL: (
        "Publish a reusable modular skill (SKILL.md + optional helper scripts) into the tenant-isolated Harness registry."
    ),
    MCPToolName.QUERY_CONTEXT_GRAPH: (
        "Query the cloud PostgreSQL Context Graph (in-memory NetworkX DiGraph) around a target node_id up to radius depth."
    ),
    MCPToolName.UPSERT_CONTEXT_NODE: (
        "Create or update a cloud Context Graph node in PostgreSQL with No Broken Links validation and AI Traces logging."
    ),
    MCPToolName.GET_FACTORY_STATUS: (
        "Inspect health and tenant-scoped metrics of PostgreSQL, Redis, EmbeddingClient, Tier 2 providers, and cloud Context Graph."
    ),
    MCPToolName.MANAGE_DECISION_PROVIDERS: (
        "List or update Tier 2 Decision API provider priority, enabled state, or circuit breaker without exposing API keys."
    ),
    MCPToolName.RUN_MAINTENANCE: (
        "Run deterministic database maintenance: deduplicate session compactions, prune aged hook events, and execute VACUUM."
    ),
}


def _make_json_tool_result(payload: dict[str, Any]) -> CallToolResult:
    """Упаковывает словарь результата в `CallToolResult` с `content` и `structuredContent`."""
    return CallToolResult(
        content=[TextContent(type="text", text=serialize_tool_json(payload))],
        structured_content=payload,
    )


async def _execute_harness_write_with_elicitation(
    *,
    service: CoopMCPToolService,
    ctx: Context[Any, Any] | None,
    tool_name: str,
    component_type: str,
    slug: str,
    title: str,
    description: str,
    content: str,
    scope: str,
    stack_tags: list[str] | None,
    metadata: dict[str, Any] | None,
    project_id: str,
    confirmed: bool,
    telemetry_args: dict[str, Any],
) -> CallToolResult | InputRequiredResult:
    """Единый конвейер `Probe -> Elicitation -> Compose` для `coop_propose_harness_edit` и `coop_publish_skill`."""
    start_t = time.perf_counter()
    probe = await service.probe_harness_candidate(
        component_type=component_type,
        slug=slug,
        title=title,
        description=description,
        content=content,
        scope=scope,
        stack_tags=stack_tags,
        metadata=metadata,
        project_id=project_id,
    )
    if not probe["probed_approved"]:
        rejected = dict(probe["result"])
        await service.record_tool_telemetry(
            tool_name=tool_name,
            project_id=project_id,
            args_payload=telemetry_args,
            result_payload=rejected,
            start_t=start_t,
            summary_note=f"status={rejected.get('status')} score={rejected.get('score')}",
        )
        return _make_json_tool_result(rejected)

    prepared = probe["prepared"]
    decision = await resolve_harness_confirmation(
        ctx=ctx,
        slug=str(prepared["slug"]),
        component_type=str(prepared["component_type"]),
        title=str(prepared["title"]),
        scope=str(prepared["scope"]),
        stack_tags=list(prepared["stack_tags"]),
        probe_score=float(prepared["score"]),
        probe_reason=str(prepared["reason"]),
        confirmed=confirmed,
    )
    if decision.input_required is not None:
        return decision.input_required

    if decision.cancelled:
        cancelled_payload: dict[str, Any] = {
            "status": CONFIRMATION_STATUS_CANCELLED,
            "persisted": False,
            "probed": True,
            "slug": str(prepared["slug"]),
            "component_type": str(prepared["component_type"]),
            "score": round(float(prepared["score"]), 3),
        }
        await service.record_tool_telemetry(
            tool_name=tool_name,
            project_id=project_id,
            tenant_id=str(prepared["tenant_id"]),
            args_payload=telemetry_args,
            result_payload=cancelled_payload,
            start_t=start_t,
            summary_note=f"status={CONFIRMATION_STATUS_CANCELLED}",
        )
        return _make_json_tool_result(cancelled_payload)

    if decision.fallback_payload is not None:
        await service.record_tool_telemetry(
            tool_name=tool_name,
            project_id=project_id,
            tenant_id=str(prepared["tenant_id"]),
            args_payload=telemetry_args,
            result_payload=decision.fallback_payload,
            start_t=start_t,
            summary_note=f"status={decision.fallback_payload.get('status')}",
        )
        return _make_json_tool_result(decision.fallback_payload)

    if not decision.approved:
        unapproved_payload: dict[str, Any] = {
            "status": CONFIRMATION_STATUS_CANCELLED,
            "persisted": False,
            "probed": True,
            "slug": str(prepared["slug"]),
            "component_type": str(prepared["component_type"]),
            "score": round(float(prepared["score"]), 3),
        }
        return _make_json_tool_result(unapproved_payload)

    composed = await service.commit_propose_harness_edit(prepared)
    await service.record_tool_telemetry(
        tool_name=tool_name,
        project_id=project_id,
        tenant_id=str(prepared["tenant_id"]),
        args_payload=telemetry_args,
        result_payload=composed,
        start_t=start_t,
        summary_note=f"status={composed.get('status')} score={composed.get('score')}",
    )
    return _make_json_tool_result(composed)


class CoopMCPGateway:
    """Нативный транспортный адаптер `MCPServer` (`Streamable HTTP /mcp`) с расширениями Tasks, Elicitation и MCP Apps."""

    def __init__(
        self,
        app: FastAPI,
        service: CoopMCPToolService,
        *,
        extensions: Sequence[Extension] | None = None,
    ) -> None:
        self._app: FastAPI = app
        self._service: CoopMCPToolService = service
        self._extensions: Sequence[Extension] | None = extensions
        self._task_manager: TaskManager = TaskManager(app)
        self._apps: Apps = build_mcp_apps_extension()
        self._mcp_server: MCPServer = self._build_mcp_server(extensions=extensions)

    @property
    def mcp_server(self) -> MCPServer:
        """Возвращает нативный экземпляр `MCPServer` (`mcp>=2.3.0`)."""
        return self._mcp_server

    @property
    def task_manager(self) -> TaskManager:
        """Возвращает менеджер асинхронных MCP-задач."""
        return self._task_manager

    @property
    def apps(self) -> Apps:
        """Возвращает расширение `Apps` (`io.modelcontextprotocol/ui`)."""
        return self._apps

    @property
    def has_native_fastmcp(self) -> bool:
        """Возвращает `True`, подтверждая работу через нативный `MCPServer`."""
        return self._mcp_server is not None

    @staticmethod
    def _build_transport_security(settings: CoreSettings) -> TransportSecuritySettings:
        """Конфигурирует DNS rebinding защиту так, чтобы исключить ложные `421 Invalid Host`."""
        explicit_hosts = settings.mcp_allowed_hosts_list
        if explicit_hosts:
            return TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=explicit_hosts,
            )
        if settings.host in LOCALHOST_BIND_HOSTS and not settings.public_base_url.strip():
            return TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=list(LOCALHOST_ALLOWED_PATTERNS),
            )
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    def _register_ui_tools_on_apps(self) -> None:
        """Регистрирует 2 UI-инструмента исключительно через `@self._apps.tool(...)` до инициализации `MCPServer`."""
        service = self._service

        status_ann = TOOL_ANNOTATIONS[MCPToolName.GET_FACTORY_STATUS]
        graph_ann = TOOL_ANNOTATIONS[MCPToolName.QUERY_CONTEXT_GRAPH]

        @self._apps.tool(
            resource_uri=UI_STATUS_URI,
            meta=TOOL_STATUS_ENTRYPOINTS,
            name=MCPToolName.GET_FACTORY_STATUS.value,
            title=str(status_ann.get("title") or MCPToolName.GET_FACTORY_STATUS.value),
            description=TOOL_DESCRIPTIONS[MCPToolName.GET_FACTORY_STATUS],
            annotations=ToolAnnotations.model_validate(status_ann),
        )
        async def coop_get_factory_status(
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug to include cloud Context Graph validation in the status report."),
            ] = "",
        ) -> CallToolResult:
            data = await service.get_factory_status(project_id=project_id)
            return _make_json_tool_result(data)

        @self._apps.tool(
            resource_uri=UI_CONTEXT_GRAPH_URI,
            meta=TOOL_CONTEXT_GRAPH_ENTRYPOINTS,
            name=MCPToolName.QUERY_CONTEXT_GRAPH.value,
            title=str(graph_ann.get("title") or MCPToolName.QUERY_CONTEXT_GRAPH.value),
            description=TOOL_DESCRIPTIONS[MCPToolName.QUERY_CONTEXT_GRAPH],
            annotations=ToolAnnotations.model_validate(graph_ann),
        )
        async def coop_query_context_graph(
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug stored in cloud Context Graph; empty returns all tenant nodes."),
            ] = "",
            node_id: Annotated[
                str,
                Field(description="Optional target node ID (e.g. 'mod-python-core') to center the subgraph query; empty returns the full graph."),
            ] = "",
            depth: Annotated[
                int,
                Field(description="Neighborhood traversal depth around node_id."),
            ] = DEFAULT_SUBGRAPH_DEPTH,
        ) -> CallToolResult:
            data = await service.query_context_graph(
                project_id=project_id,
                node_id=node_id,
                depth=depth,
            )
            return _make_json_tool_result(data)

    def _build_mcp_server(
        self,
        *,
        extensions: Sequence[Extension] | None = None,
    ) -> MCPServer:
        """Создаёт `MCPServer`, подключает `Apps` и `TasksExtension`, регистрирует тулы, ресурсы и промпты."""
        settings: CoreSettings = getattr(self._app.state, "settings", None) or get_settings()
        self._register_ui_tools_on_apps()

        tasks_ext = TasksExtension(
            self._task_manager,
            default_tenant_id=settings.default_tenant_id,
        )
        effective_extensions: list[Extension] = [self._apps, tasks_ext, *(extensions or ())]

        mcp_server = MCPServer(
            name=MCP_SERVER_NAME,
            title=MCP_SERVER_TITLE,
            version=__version__,
            instructions=MCP_SERVER_INSTRUCTIONS,
            extensions=effective_extensions,
        )

        self._register_tools(mcp_server)
        register_mcp_resources(mcp_server, self._service)
        register_mcp_prompts(mcp_server)

        mcp_server.streamable_http_app(
            streamable_http_path=MCP_HTTP_PATH,
            json_response=True,
            stateless_http=True,
            host=settings.host,
            transport_security=self._build_transport_security(settings),
        )
        return mcp_server

    def _register_tools(self, mcp_server: MCPServer) -> None:
        """Регистрирует 8 не-UI облачных инструментов в `MCPServer` (UI-тулы уже добавлены через `Apps`)."""
        service = self._service
        task_manager = self._task_manager

        async def coop_search_memory(
            query: Annotated[
                str,
                Field(description="Natural language search query or error message to match against memories."),
            ],
            stack_tags: Annotated[
                list[str] | None,
                Field(description="Optional technology stack tags to filter relevant memories (e.g. ['python', 'fastapi'])."),
            ] = None,
            limit: Annotated[
                int,
                Field(description="Maximum number of top-ranked memory records to return."),
            ] = DEFAULT_SEARCH_MEMORY_LIMIT,
            include_compactions: Annotated[
                bool,
                Field(description="Whether to also search archived post-compaction session summaries."),
            ] = False,
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug to scope memory and compaction results."),
            ] = "",
        ) -> dict[str, Any]:
            return await service.search_memory(
                query=query,
                stack_tags=stack_tags,
                limit=limit,
                include_compactions=include_compactions,
                project_id=project_id,
            )

        async def coop_learn_memory(
            title: Annotated[
                str,
                Field(description="Concise title summarizing the resolved issue or architectural lesson."),
            ],
            error_symptom: Annotated[
                str,
                Field(description="Exact error symptom, stack trace pattern, or failure condition."),
            ],
            solution: Annotated[
                str,
                Field(description="Verified root cause explanation and step-by-step fix."),
            ],
            stack_tags: Annotated[
                list[str] | None,
                Field(description="Technology stack tags associated with this memory (defaults to ['global'])."),
            ] = None,
            scope: Annotated[
                str,
                Field(description="Visibility scope of the memory ('global' or 'domain')."),
            ] = ScopeType.GLOBAL.value,
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug where the fix was discovered."),
            ] = "",
        ) -> dict[str, Any]:
            return await service.learn_memory(
                title=title,
                error_symptom=error_symptom,
                solution=solution,
                stack_tags=stack_tags,
                scope=scope,
                project_id=project_id,
            )

        async def coop_get_skill(
            slug: Annotated[
                str,
                Field(description="Unique kebab-case slug of the Harness skill or rule to load."),
            ],
        ) -> dict[str, Any]:
            return await service.get_skill(slug=slug)

        async def coop_propose_harness_edit(
            component_type: Annotated[
                str,
                Field(description="Target Harness component category (system_prompt, guardrail, skill, tool_guidance, script, subagent, middleware)."),
            ],
            slug: Annotated[
                str,
                Field(description="Unique kebab-case identifier for the component."),
            ],
            title: Annotated[
                str,
                Field(description="Human-readable title of the Harness component."),
            ],
            description: Annotated[
                str,
                Field(description="Summary of when and why this component should be applied."),
            ],
            content: Annotated[
                str,
                Field(description="Full Markdown body or executable script content of the component."),
            ],
            ctx: Context[Any, Any],
            scope: Annotated[
                str,
                Field(description="Applicability scope ('global' or 'domain')."),
            ] = ScopeType.GLOBAL.value,
            stack_tags: Annotated[
                list[str] | None,
                Field(description="Stack tags governing automatic activation of this component."),
            ] = None,
            metadata: Annotated[
                dict[str, Any] | None,
                Field(description="Optional structured metadata (e.g. execution_mode, hook trigger, guardrail rules)."),
            ] = None,
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug where the component was authored."),
            ] = "",
            confirmed: Annotated[
                bool,
                Field(description="Set true to explicitly confirm persisting the probed Harness component."),
            ] = False,
        ) -> CallToolResult | InputRequiredResult:
            return await _execute_harness_write_with_elicitation(
                service=service,
                ctx=ctx,
                tool_name=MCPToolName.PROPOSE_HARNESS_EDIT.value,
                component_type=component_type,
                slug=slug,
                title=title,
                description=description,
                content=content,
                scope=scope,
                stack_tags=stack_tags,
                metadata=metadata,
                project_id=project_id,
                confirmed=confirmed,
                telemetry_args={
                    "slug": slug,
                    "component_type": component_type,
                    "title": title,
                    "scope": scope,
                    "stack_tags": stack_tags or [],
                    "project_id": project_id,
                    "confirmed": confirmed,
                },
            )

        async def coop_publish_skill(
            slug: Annotated[
                str,
                Field(description="Unique kebab-case skill identifier."),
            ],
            description: Annotated[
                str,
                Field(description="Trigger description explaining when the agent should activate this skill."),
            ],
            instructions_md: Annotated[
                str,
                Field(description="Full Markdown instructions (SKILL.md body) for executing the skill."),
            ],
            ctx: Context[Any, Any],
            stack_tags: Annotated[
                list[str] | None,
                Field(description="Technology stack tags associated with the skill."),
            ] = None,
            helper_scripts: Annotated[
                dict[str, str] | None,
                Field(description="Optional mapping of relative script filenames to script contents."),
            ] = None,
            project_id: Annotated[
                str,
                Field(description="Optional logical project slug from which the skill is published."),
            ] = "",
            confirmed: Annotated[
                bool,
                Field(description="Set true to explicitly confirm persisting the probed skill."),
            ] = False,
        ) -> CallToolResult | InputRequiredResult:
            inferred_scope = service.infer_skill_scope(stack_tags)
            return await _execute_harness_write_with_elicitation(
                service=service,
                ctx=ctx,
                tool_name=MCPToolName.PUBLISH_SKILL.value,
                component_type=ComponentType.SKILL.value,
                slug=slug,
                title=slug,
                description=description,
                content=instructions_md,
                scope=inferred_scope,
                stack_tags=stack_tags,
                metadata={"helper_scripts": dict(helper_scripts or {})},
                project_id=project_id,
                confirmed=confirmed,
                telemetry_args={
                    "slug": slug,
                    "description": description,
                    "stack_tags": stack_tags or [],
                    "project_id": project_id,
                    "confirmed": confirmed,
                },
            )

        async def coop_upsert_context_node(
            entity_class: Annotated[
                str,
                Field(description="Ontology class of the context node ('Module', 'Contract', or 'Decision')."),
            ],
            node_id: Annotated[
                str,
                Field(description="Canonical node identifier (e.g. 'mod-python-core', 'contract-mcp-and-http-api')."),
            ],
            name: Annotated[
                str,
                Field(description="Human-readable display title of the context node."),
            ],
            files: Annotated[
                list[str],
                Field(description="List of relative repository file paths governed or implemented by this node."),
            ],
            body_md: Annotated[
                str,
                Field(description="Markdown body describing the architecture, contracts, and data flow of the node."),
            ],
            trace_note: Annotated[
                str,
                Field(description="Audit log entry appended to the 'AI Traces' section of the node."),
            ],
            project_id: Annotated[
                str,
                Field(description="Logical project slug owning this node in PostgreSQL."),
            ] = DEFAULT_PROJECT_SLUG,
            stack: Annotated[
                list[str] | None,
                Field(description="Optional list of stack tags for this node."),
            ] = None,
            depends_on: Annotated[
                list[str] | None,
                Field(description="Optional list of node IDs that this node depends on."),
            ] = None,
            implements: Annotated[
                list[str] | None,
                Field(description="Optional list of Contract node IDs implemented by this node."),
            ] = None,
            governed_by: Annotated[
                list[str] | None,
                Field(description="Optional list of Decision (ADR) node IDs governing this node."),
            ] = None,
            status: Annotated[
                str,
                Field(description="Lifecycle status of the node ('Active', 'Draft', or 'Deprecated')."),
            ] = ContextEntityStatus.ACTIVE.value,
            conversation_id: Annotated[
                str,
                Field(description="Optional active session conversation ID used to mark context sync in Redis."),
            ] = "",
        ) -> dict[str, Any]:
            return await service.upsert_context_node(
                entity_class=entity_class,
                node_id=node_id,
                name=name,
                files=files,
                body_md=body_md,
                trace_note=trace_note,
                project_id=project_id,
                stack=stack,
                depends_on=depends_on,
                implements=implements,
                governed_by=governed_by,
                status=status,
                conversation_id=conversation_id,
            )

        async def coop_manage_decision_providers(
            action: Annotated[
                str,
                Field(description="Operation to perform on Tier 2 providers ('list' or 'update')."),
            ] = PROVIDER_ACTION_LIST,
            name: Annotated[
                str,
                Field(description="Provider name (required when action is 'update')."),
            ] = "",
            priority: Annotated[
                int | None,
                Field(description="Optional new routing priority (lower number = higher priority)."),
            ] = None,
            enabled: Annotated[
                bool | None,
                Field(description="Optional flag to enable or disable the provider at runtime."),
            ] = None,
            reset_circuit: Annotated[
                bool,
                Field(description="Whether to reset the provider's circuit breaker state."),
            ] = False,
        ) -> dict[str, Any]:
            return await service.manage_decision_providers(
                action=action,
                name=name,
                priority=priority,
                enabled=enabled,
                reset_circuit=reset_circuit,
            )

        async def coop_run_maintenance(
            retention_days: Annotated[
                int,
                Field(description="Retention window in days for pruning aged hook_events rows."),
            ] = DEFAULT_HOOK_RETENTION_DAYS,
            deduplicate_compactions: Annotated[
                bool,
                Field(description="Whether to deduplicate older session compaction checkpoints per conversation."),
            ] = True,
            vacuum_full: Annotated[
                bool,
                Field(description="Whether to run VACUUM FULL ANALYZE instead of lightweight VACUUM ANALYZE."),
            ] = False,
            wait_for_completion: Annotated[
                bool,
                Field(description="If true, await maintenance synchronously instead of returning an async MCP Task handle."),
            ] = False,
        ) -> dict[str, Any]:
            return await service.run_maintenance(
                retention_days=retention_days,
                deduplicate_compactions=deduplicate_compactions,
                vacuum_full=vacuum_full,
                wait_for_completion=wait_for_completion,
                task_manager=task_manager,
            )

        wrappers: dict[MCPToolName, Any] = {
            MCPToolName.SEARCH_MEMORY: coop_search_memory,
            MCPToolName.LEARN_MEMORY: coop_learn_memory,
            MCPToolName.GET_SKILL: coop_get_skill,
            MCPToolName.PROPOSE_HARNESS_EDIT: coop_propose_harness_edit,
            MCPToolName.PUBLISH_SKILL: coop_publish_skill,
            MCPToolName.UPSERT_CONTEXT_NODE: coop_upsert_context_node,
            MCPToolName.MANAGE_DECISION_PROVIDERS: coop_manage_decision_providers,
            MCPToolName.RUN_MAINTENANCE: coop_run_maintenance,
        }

        for tool_enum, wrapper_fn in wrappers.items():
            raw_ann = TOOL_ANNOTATIONS[tool_enum]
            mcp_server.add_tool(
                wrapper_fn,
                name=tool_enum.value,
                title=str(raw_ann.get("title") or tool_enum.value),
                description=TOOL_DESCRIPTIONS[tool_enum],
                annotations=ToolAnnotations.model_validate(raw_ann),
            )

    def _tool_handler_map(self) -> dict[MCPToolName, Any]:
        """Возвращает отображение канонических имён `MCPToolName` на асинхронные методы сервиса."""
        return {
            MCPToolName.SEARCH_MEMORY: self._service.search_memory,
            MCPToolName.LEARN_MEMORY: self._service.learn_memory,
            MCPToolName.GET_SKILL: self._service.get_skill,
            MCPToolName.PROPOSE_HARNESS_EDIT: self._service.propose_harness_edit,
            MCPToolName.PUBLISH_SKILL: self._service.publish_skill,
            MCPToolName.QUERY_CONTEXT_GRAPH: self._service.query_context_graph,
            MCPToolName.UPSERT_CONTEXT_NODE: self._service.upsert_context_node,
            MCPToolName.GET_FACTORY_STATUS: self._service.get_factory_status,
            MCPToolName.MANAGE_DECISION_PROVIDERS: self._service.manage_decision_providers,
            MCPToolName.RUN_MAINTENANCE: self._service.run_maintenance,
        }

    def list_tools_payload(self) -> list[dict[str, Any]]:
        """Возвращает спецификации всех зарегистрированных инструментов из единого реестра `MCPServer`."""
        payload: list[dict[str, Any]] = []
        for tool in self._mcp_server._tool_manager.list_tools():
            annotations_dict = (
                tool.annotations.model_dump(by_alias=True, exclude_none=True)
                if tool.annotations is not None
                else {}
            )
            entry: dict[str, Any] = {
                "name": tool.name,
                "title": tool.title or tool.name,
                "description": tool.description or "",
                "inputSchema": dict(tool.parameters),
                "annotations": annotations_dict,
            }
            if tool.meta is not None:
                entry["_meta"] = dict(tool.meta)
            payload.append(entry)
        return payload

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Вызывает инструмент `MCPToolName` по имени и возвращает его структурированный словарь."""
        try:
            tool_enum = MCPToolName(name)
        except ValueError as exc:
            raise KeyError(f"Unknown MCP tool '{name}'") from exc

        handler = self._tool_handler_map()[tool_enum]
        clean_args = {
            k: v for k, v in (arguments or {}).items() if v is not None
        }
        return await handler(**clean_args)

    def mount(self, app: FastAPI) -> None:
        """Монтирует нативный `StreamableHTTPASGIApp` как `Route('/mcp')` без 307-редиректов."""
        app.router.routes[:] = [
            route
            for route in app.router.routes
            if getattr(route, "path", None) != MCP_HTTP_PATH
        ]
        app.router.routes.append(
            Route(
                MCP_HTTP_PATH,
                endpoint=StreamableHTTPASGIApp(self._mcp_server.session_manager),
                methods=["GET", "POST", "DELETE"],
            )
        )

    @asynccontextmanager
    async def run_lifespan(self) -> AsyncIterator[None]:
        """Запускает и корректно завершает `session_manager` нативного `MCPServer` и фоновые MCP-задачи."""
        async with self._mcp_server.session_manager.run():
            try:
                yield
            finally:
                await self._task_manager.shutdown()


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_SERVER_INSTRUCTIONS",
    "MCP_SERVER_NAME",
    "MCP_SERVER_TITLE",
    "TOOL_ANNOTATIONS",
    "TOOL_DESCRIPTIONS",
    "CoopMCPGateway",
]
