"""Прикладной сервис 10 облачных инструментов протокола Model Context Protocol (`CoopMCPToolService`, Layer 2).

Связывает транспортный уровень `MCPServer` (`Streamable HTTP /mcp`) с облачными сервисами ядра:
- Долгосрочной гибридной памятью опыта (`coop_search_memory`, `coop_learn_memory`).
- Динамическим извлечением инструкций навыков и правил (`coop_get_skill`).
- Замкнутым циклом эволюции правил и навыков `Harness` (`coop_propose_harness_edit`, `coop_publish_skill`).
- Облачным Контекстным Графом в PostgreSQL + in-memory `nx.DiGraph` (`coop_query_context_graph`, `coop_upsert_context_node`).
- Диагностикой состояния фабрики, управлением провайдерами Tier 2 и обслуживанием БД (`coop_get_factory_status`, `coop_manage_decision_providers`, `coop_run_maintenance`).

Инварианты Cloud-Native безопасности:
- Zero Local FS: полное отсутствие чтения/записи локальной файловой системы пользователя.
- Strict Multi-Tenancy: `tenant_id` извлекается исключительно из `AuthContext`, а не из аргументов вызова.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import networkx as nx
from pydantic import ValidationError

from src.core.api.deps import _log_mcp_tool_event
from src.core.auth import ADMIN_SCOPE, AuthContext, get_current_auth_context
from src.core.config import DEFAULT_TENANT_ID, CoreSettings, get_settings
from src.core.db.compactions import CompactionArchiveStore
from src.core.decision.engine import DecisionEngine
from src.core.decision.models import DecisionRequest
from src.core.decision.providers import RuntimeProviderPool
from src.core.enums import (
    AuthMode,
    ComponentStatus,
    ComponentType,
    ContextEntityClass,
    ContextEntityStatus,
    ContextRelationType,
    DecisionDomain,
    EmbeddingTaskType,
    MCPToolName,
    RedisFlag,
    ScopeType,
    SessionMetaField,
    VerdictAction,
)
from src.core.graph.context_graph import (
    DEFAULT_SUBGRAPH_DEPTH,
    ENTITY_CLASS_TO_FOLDER,
    ContextNode,
    ContextNodeFrontmatter,
    GraphEdge,
    GraphValidationReport,
    SubgraphQueryResult,
    _extract_existing_trace_lines,
    _merge_body_with_ai_traces,
    _render_node_markdown,
    extract_wiki_links,
    split_frontmatter_and_body,
)
from src.core.graph.markdown_merge import compute_normalized_content_hash
from src.core.harness.compiler import HarnessCompiler, normalize_stack_tags
from src.core.harness.dynamic_rag import increment_components_usage
from src.core.harness.seed import DEFAULT_HARNESS_SEEDS
from src.core.mcp.elicitation import build_confirmation_fallback_payload
from src.core.services.antigravity import AntigravitySDKService
from src.core.services.embeddings import EmbeddingClient, format_pgvector
from src.core.services.maintenance import (
    DEFAULT_HOOK_RETENTION_DAYS,
    HarnessMaintenanceService,
)
from src.core.telemetry import build_and_log_mcp_telemetry

if TYPE_CHECKING:
    from fastapi import FastAPI

    from src.core.db.postgres import PostgresDatabase
    from src.core.db.redis_client import RedisSessionStore
    from src.core.mcp.tasks import TaskManager

logger = logging.getLogger("mcp_coop.core.mcp.tools")

PROVIDER_ACTION_LIST: str = "list"
PROVIDER_ACTION_UPDATE: str = "update"
DEFAULT_PROJECT_SLUG: str = "default"
DEFAULT_SEARCH_MEMORY_LIMIT: int = 5
MAX_NODE_EMBED_CHARS: int = 2_000
MAX_SKILL_SUMMARY_CHARS: int = 40
TENANT_ISOLATION_GUARD_TIER: str = "tenant_isolation_guard"
CROSS_TENANT_OVERWRITE_REASON: str = "Cross-tenant or system slug overwrite denied"

SELECT_SKILL_BY_SLUG_SQL: str = """
SELECT
    id,
    slug,
    component_type,
    scope,
    stack_tags,
    title,
    description,
    content,
    metadata,
    version,
    tenant_id
FROM harness_components
WHERE slug = $1
  AND status = $2
  AND tenant_id IN ($3, $4)
ORDER BY (tenant_id = $3) DESC, updated_at DESC
LIMIT 1
"""

SELECT_COMPONENT_TENANT_SQL: str = """
SELECT tenant_id
FROM harness_components
WHERE slug = $1
LIMIT 1
"""

UPSERT_HARNESS_COMPONENT_SQL: str = """
INSERT INTO harness_components (
    slug,
    component_type,
    scope,
    stack_tags,
    title,
    description,
    content,
    metadata,
    status,
    score,
    source_project_path,
    embedding,
    tenant_id,
    version,
    updated_at
)
VALUES ($1, $2, $3, $4::text[], $5, $6, $7, $8::jsonb, $9, $10, $11, $12::vector, $13, 1, NOW())
ON CONFLICT (slug) DO UPDATE SET
    component_type = EXCLUDED.component_type,
    scope = EXCLUDED.scope,
    stack_tags = EXCLUDED.stack_tags,
    title = EXCLUDED.title,
    description = EXCLUDED.description,
    content = EXCLUDED.content,
    metadata = EXCLUDED.metadata,
    status = EXCLUDED.status,
    score = EXCLUDED.score,
    source_project_path = EXCLUDED.source_project_path,
    embedding = COALESCE(EXCLUDED.embedding, harness_components.embedding),
    version = harness_components.version + 1,
    updated_at = NOW()
WHERE harness_components.tenant_id = EXCLUDED.tenant_id
RETURNING id, version
"""

SELECT_CLOUD_CONTEXT_NODES_SQL: str = """
SELECT
    node_id,
    entity_class,
    relative_path,
    content,
    content_hash,
    project_slug
FROM project_context_nodes
WHERE tenant_id = $1
  AND ($2::text = '' OR project_slug = $2 OR project_id::text = $2)
ORDER BY node_id ASC
"""

SELECT_PROJECT_BY_SLUG_SQL: str = """
SELECT id
FROM projects
WHERE tenant_id = $1
  AND project_slug = $2
LIMIT 1
"""

INSERT_CLOUD_PROJECT_SQL: str = """
INSERT INTO projects (
    workspace_path,
    tenant_id,
    project_slug,
    name,
    agent_type,
    stack_tags
)
VALUES (NULL, $1, $2, $2, $3, $4::text[])
ON CONFLICT (tenant_id, project_slug) WHERE project_slug <> ''
DO UPDATE SET last_synced_at = NOW()
RETURNING id
"""

SELECT_EXISTING_CLOUD_NODE_CONTENT_SQL: str = """
SELECT content
FROM project_context_nodes
WHERE tenant_id = $1
  AND project_slug = $2
  AND node_id = $3
LIMIT 1
"""

UPSERT_CLOUD_CONTEXT_NODE_SQL: str = """
INSERT INTO project_context_nodes (
    project_id,
    tenant_id,
    project_slug,
    workspace_path,
    relative_path,
    node_id,
    entity_class,
    content,
    content_hash,
    base_hash,
    embedding,
    file_updated_at,
    updated_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9, $10::vector, NOW(), NOW())
ON CONFLICT (tenant_id, project_slug, node_id) WHERE project_slug <> ''
DO UPDATE SET
    project_id = EXCLUDED.project_id,
    workspace_path = EXCLUDED.workspace_path,
    relative_path = EXCLUDED.relative_path,
    entity_class = EXCLUDED.entity_class,
    content = EXCLUDED.content,
    content_hash = EXCLUDED.content_hash,
    base_hash = EXCLUDED.base_hash,
    embedding = COALESCE(EXCLUDED.embedding, project_context_nodes.embedding),
    file_updated_at = NOW(),
    updated_at = NOW()
"""

SELECT_TENANT_PROVIDERS_SQL: str = """
SELECT
    name,
    dialect,
    base_url,
    model,
    priority,
    timeout_ms,
    enabled,
    metadata
FROM decision_providers
WHERE tenant_id = $1
ORDER BY priority ASC, name ASC
"""

UPDATE_TENANT_PROVIDER_SQL: str = """
UPDATE decision_providers
SET
    priority = COALESCE($3, priority),
    enabled = COALESCE($4, enabled),
    updated_at = NOW()
WHERE tenant_id = $1
  AND name = $2
RETURNING name, dialect, base_url, model, priority, timeout_ms, enabled, metadata
"""


def _parse_json_mapping(raw_value: Any) -> dict[str, Any]:
    """Безопасно нормализует JSONB/строку метаданных в словарь."""
    if isinstance(raw_value, Mapping):
        return dict(raw_value)
    if isinstance(raw_value, str) and raw_value.strip():
        try:
            loaded = json.loads(raw_value)
            if isinstance(loaded, Mapping):
                return dict(loaded)
        except ValueError:
            return {}
    return {}


def _build_cloud_context_graph(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[nx.DiGraph, dict[str, ContextNode], GraphValidationReport]:
    """Собирает ориентированный граф `nx.DiGraph` из строк `project_context_nodes` без дискового I/O.

    Почему проверка `missing_files` намеренно остаётся пустой в cloud-режиме:
    - Сервер не имеет доступа к локальной ФС клиентов; целостность графа определяется
      валидностью YAML frontmatter (`parse_errors`) и разрешимостью `[[wiki-links]]` (`broken_links`).
    """
    graph = nx.DiGraph()
    nodes: dict[str, ContextNode] = {}
    parse_errors: dict[str, str] = {}
    broken_links: dict[str, list[str]] = {}

    for row in rows:
        raw_content = str(row.get("content") or "")
        rel_path = str(row.get("relative_path") or "")
        fallback_id = str(row.get("node_id") or "").strip() or rel_path or "unknown"
        try:
            raw_fm, body_block = split_frontmatter_and_body(raw_content)
            frontmatter = ContextNodeFrontmatter.model_validate(raw_fm)
        except (ValueError, TypeError, ValidationError) as exc:
            parse_errors[rel_path or fallback_id] = str(exc)
            continue

        node = ContextNode(
            frontmatter=frontmatter,
            body_md=body_block,
            relative_path=rel_path,
        )
        nodes[frontmatter.id] = node
        graph.add_node(frontmatter.id)

    for nid, node in nodes.items():
        relation_groups: list[tuple[ContextRelationType, list[str]]] = [
            (ContextRelationType.DEPENDS_ON, extract_wiki_links(node.frontmatter.depends_on)),
            (ContextRelationType.IMPLEMENTS, extract_wiki_links(node.frontmatter.implements)),
            (ContextRelationType.GOVERNED_BY, extract_wiki_links(node.frontmatter.governed_by)),
            (
                ContextRelationType.REFERENCES,
                [
                    target
                    for target in extract_wiki_links(node.body_md)
                    if target != nid
                ],
            ),
        ]

        node_broken_targets: list[str] = []
        for relation_type, targets in relation_groups:
            for target_id in targets:
                if target_id not in nodes:
                    if target_id not in node_broken_targets:
                        node_broken_targets.append(target_id)
                    continue
                if not graph.has_edge(nid, target_id):
                    graph.add_edge(nid, target_id, relation=relation_type.value)

        if node_broken_targets:
            broken_links[nid] = node_broken_targets

    validation = GraphValidationReport(
        is_valid=not broken_links and not parse_errors,
        node_count=graph.number_of_nodes(),
        edge_count=graph.number_of_edges(),
        missing_files={},
        broken_links=broken_links,
        parse_errors=parse_errors,
    )
    return graph, nodes, validation


class CoopMCPToolService:
    """Фасад бизнес-логики 10 облачных MCP-инструментов с динамическим разрешением зависимостей из `app.state`."""

    def __init__(self, app: FastAPI) -> None:
        self._app: FastAPI = app

    @property
    def _settings(self) -> CoreSettings:
        """Возвращает активные настройки из `app.state.settings` или глобальный синглтон."""
        return getattr(self._app.state, "settings", None) or get_settings()

    @property
    def _db(self) -> PostgresDatabase | None:
        """Возвращает активный пул PostgreSQL из `app.state.db`."""
        return getattr(self._app.state, "db", None)

    @property
    def _redis(self) -> RedisSessionStore | None:
        """Возвращает активное хранилище Redis из `app.state.redis`."""
        return getattr(self._app.state, "redis", None)

    @property
    def _embedding_client(self) -> EmbeddingClient:
        """Возвращает или лениво создаёт клиент векторных эмбеддингов в `app.state.embedding_client`."""
        client: EmbeddingClient | None = getattr(
            self._app.state,
            "embedding_client",
            None,
        )
        if client is None:
            client = EmbeddingClient(self._settings)
            self._app.state.embedding_client = client
        return client

    @property
    def _antigravity_sdk(self) -> AntigravitySDKService:
        """Возвращает или лениво создаёт `AntigravitySDKService` в `app.state.antigravity_sdk`."""
        sdk_svc: AntigravitySDKService | None = getattr(
            self._app.state,
            "antigravity_sdk",
            None,
        )
        if sdk_svc is None:
            sdk_svc = AntigravitySDKService(self._settings)
            self._app.state.antigravity_sdk = sdk_svc
        return sdk_svc

    @property
    def _provider_pool(self) -> RuntimeProviderPool:
        """Возвращает или лениво создаёт пул провайдеров Tier 2 в `app.state.provider_pool`."""
        pool: RuntimeProviderPool | None = getattr(
            self._app.state,
            "provider_pool",
            None,
        )
        if pool is None:
            pool = RuntimeProviderPool(db=self._db, redis=self._redis)
            self._app.state.provider_pool = pool
        else:
            if self._db is not None and pool._db is not self._db:
                pool._db = self._db
            if self._redis is not None and pool._redis is not self._redis:
                pool._redis = self._redis
        return pool

    @property
    def _compiler(self) -> HarnessCompiler:
        """Возвращает или лениво создаёт компилятор харнеса в `app.state.compiler`."""
        compiler: HarnessCompiler | None = getattr(self._app.state, "compiler", None)
        if compiler is None:
            compiler = HarnessCompiler(db=self._db, redis=self._redis)
            self._app.state.compiler = compiler
        return compiler

    @property
    def _engine(self) -> DecisionEngine:
        """Возвращает или лениво создаёт `DecisionEngine` с актуальными ссылками на `db`, `redis` и `embedding_client`."""
        engine: DecisionEngine | None = getattr(
            self._app.state,
            "decision_engine",
            None,
        )
        if engine is None:
            engine = DecisionEngine(
                db=self._db,
                redis=self._redis,
                provider_pool=self._provider_pool,
                compiler=self._compiler,
                embedding_client=self._embedding_client,
                antigravity_sdk=self._antigravity_sdk,
                max_consecutive_failures=self._settings.max_consecutive_cmd_failures,
            )
            self._app.state.decision_engine = engine
        else:
            if self._db is not None and engine._db is not self._db:
                engine._db = self._db
            if self._redis is not None and engine._redis is not self._redis:
                engine._redis = self._redis
            if engine._embedding_client is None:
                engine._embedding_client = self._embedding_client
        return engine

    @property
    def _compaction_store(self) -> CompactionArchiveStore:
        """Возвращает или лениво создаёт `CompactionArchiveStore` в `app.state.compaction_store`."""
        store: CompactionArchiveStore | None = getattr(
            self._app.state,
            "compaction_store",
            None,
        )
        if store is None:
            store = CompactionArchiveStore(
                db=self._db,
                embedding_client=self._embedding_client,
            )
            self._app.state.compaction_store = store
        else:
            if self._db is not None and store._db is not self._db:
                store._db = self._db
            if store._embedding_client is None:
                store._embedding_client = self._embedding_client
        return store

    @property
    def db(self) -> PostgresDatabase | None:
        """Публичный доступ к активному пулу PostgreSQL для слоёв MCP Resources и Tools."""
        return self._db

    def resolve_tenant_id(self, auth_context: AuthContext | None = None) -> str:
        """Публичный метод извлечения `tenant_id` исключительно из серверного `AuthContext`."""
        return self._resolve_tenant_id(auth_context=auth_context)

    def _resolve_tenant_id(self, auth_context: AuthContext | None = None) -> str:
        """Извлекает `tenant_id` исключительно из серверного `AuthContext` (никогда от клиента)."""
        resolved = auth_context or get_current_auth_context(
            default_tenant_id=self._settings.default_tenant_id,
        )
        return resolved.tenant_id

    @staticmethod
    def _resolve_project_slug(project_id: str = "", workspace_path: str = "") -> str:
        """Нормализует логический идентификатор проекта для облачного хранения и телеметрии."""
        clean_project = project_id.strip()
        if clean_project:
            return clean_project
        clean_workspace = workspace_path.strip()
        if clean_workspace:
            return clean_workspace
        return DEFAULT_PROJECT_SLUG

    async def record_tool_telemetry(
        self,
        *,
        tool_name: str,
        project_id: str,
        tenant_id: str | None = None,
        args_payload: dict[str, Any],
        result_payload: dict[str, Any],
        start_t: float,
        summary_note: str,
    ) -> None:
        """Публичная точка фиксации телеметрии вызова MCP-инструмента для транспортных обёрток."""
        effective_tenant = tenant_id or self._resolve_tenant_id()
        await self._record_mcp_telemetry(
            tool_name=tool_name,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=effective_tenant,
            args_payload=args_payload,
            result_payload=result_payload,
            start_t=start_t,
            summary_note=summary_note,
        )

    async def _record_mcp_telemetry(
        self,
        *,
        tool_name: str,
        project_id: str,
        tenant_id: str,
        args_payload: dict[str, Any],
        result_payload: dict[str, Any],
        start_t: float,
        summary_note: str,
    ) -> None:
        """Формирует телеметрию вызова MCP-инструмента, выводит в Docker-лог и пишет в `hook_events`."""
        annotated_note = f"tenant={tenant_id} {summary_note}".strip()
        telemetry = build_and_log_mcp_telemetry(
            tool_name=tool_name,
            workspace_path=project_id,
            args_payload=args_payload,
            result_payload=result_payload,
            duration_ms=(time.perf_counter() - start_t) * 1000.0,
            summary_note=annotated_note,
        )
        await _log_mcp_tool_event(
            self._db,
            tool_name=tool_name,
            workspace_path=project_id,
            args_payload=args_payload,
            result_payload=result_payload,
            telemetry=telemetry,
        )

    async def search_memory(
        self,
        query: str,
        stack_tags: list[str] | None = None,
        limit: int = DEFAULT_SEARCH_MEMORY_LIMIT,
        include_compactions: bool = False,
        project_id: str = "",
        workspace_path: str = "",
    ) -> dict[str, Any]:
        """Ищет решения ошибок в долгосрочной базе опыта (`memories`) и опционально сводки `/compact`."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_query = query.strip()
        clean_project_id = project_id.strip()
        clean_workspace = workspace_path.strip()
        normalized_tags = stack_tags or [ScopeType.GLOBAL.value]

        results = await self._engine.search_memories(
            clean_query,
            normalized_tags,
            limit=limit,
            tenant_id=tenant_id,
            project_id=clean_project_id,
        )
        response: dict[str, Any] = {
            "query": query,
            "count": len(results),
            "results": results,
        }
        if include_compactions:
            compactions = await self._compaction_store.search_compactions(
                clean_query,
                normalized_tags,
                workspace_path=clean_workspace or None,
                limit=limit,
                tenant_id=tenant_id,
                project_id=clean_project_id or None,
            )
            response["compactions"] = compactions
            response["compactions_count"] = len(compactions)

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.SEARCH_MEMORY.value,
            project_id=self._resolve_project_slug(project_id, workspace_path),
            tenant_id=tenant_id,
            args_payload={
                "query": query,
                "stack_tags": normalized_tags,
                "limit": limit,
                "include_compactions": include_compactions,
                "project_id": clean_project_id,
            },
            result_payload=response,
            start_t=start_t,
            summary_note=f"found={len(results)} memories",
        )
        return response

    async def learn_memory(
        self,
        title: str,
        error_symptom: str,
        solution: str,
        stack_tags: list[str] | None = None,
        scope: str = ScopeType.GLOBAL.value,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Индексирует новое решение ошибки в таблицу `memories` с изоляцией по `tenant_id`."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_project_id = project_id.strip()
        validated_scope = ScopeType(scope).value
        normalized_tags = stack_tags or [ScopeType.GLOBAL.value]

        result = await self._engine.store_memory(
            title=title,
            error_symptom=error_symptom,
            solution=solution,
            stack_tags=normalized_tags,
            scope=validated_scope,
            source_project_path=clean_project_id or None,
            tenant_id=tenant_id,
            project_id=clean_project_id,
        )
        await self._record_mcp_telemetry(
            tool_name=MCPToolName.LEARN_MEMORY.value,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=tenant_id,
            args_payload={
                "title": title,
                "error_symptom": error_symptom,
                "scope": validated_scope,
                "stack_tags": normalized_tags,
                "project_id": clean_project_id,
            },
            result_payload=result,
            start_t=start_t,
            summary_note=f'stored title="{title[:MAX_SKILL_SUMMARY_CHARS]}"',
        )
        return result

    async def get_skill(self, slug: str) -> dict[str, Any]:
        """Возвращает полный Markdown-контент активного навыка или правила Harness по его `slug`."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_slug = slug.strip()
        res_dict: dict[str, Any] = {
            "found": False,
            "slug": clean_slug,
            "error": f"Skill '{clean_slug}' not found",
        }

        if not clean_slug:
            res_dict["error"] = "Skill 'slug' is required"
        elif self._db is not None and self._db.is_connected:
            row = await self._db.pool.fetchrow(
                SELECT_SKILL_BY_SLUG_SQL,
                clean_slug,
                ComponentStatus.COMPOSED.value,
                tenant_id,
                DEFAULT_TENANT_ID,
            )
            if row is not None:
                meta = _parse_json_mapping(row.get("metadata"))
                raw_scripts = meta.get("helper_scripts")
                helper_scripts = (
                    dict(raw_scripts) if isinstance(raw_scripts, Mapping) else {}
                )
                await increment_components_usage(self._db, [clean_slug])
                res_dict = {
                    "found": True,
                    "slug": str(row["slug"]),
                    "component_type": str(row["component_type"]),
                    "title": str(row["title"]),
                    "description": str(row.get("description") or ""),
                    "stack_tags": [str(t) for t in (row.get("stack_tags") or [])],
                    "content": str(row.get("content") or ""),
                    "helper_scripts": helper_scripts,
                    "version": int(row.get("version") or 1),
                    "tenant_id": str(row.get("tenant_id") or DEFAULT_TENANT_ID),
                }
        else:
            for seed in DEFAULT_HARNESS_SEEDS:
                if (
                    seed.slug == clean_slug
                    and seed.status == ComponentStatus.COMPOSED
                    and seed.has_content
                ):
                    raw_scripts = seed.metadata.get("helper_scripts")
                    helper_scripts = (
                        dict(raw_scripts) if isinstance(raw_scripts, Mapping) else {}
                    )
                    res_dict = {
                        "found": True,
                        "slug": seed.slug,
                        "component_type": seed.component_type.value,
                        "title": seed.title,
                        "description": seed.description,
                        "stack_tags": list(seed.stack_tags),
                        "content": seed.content,
                        "helper_scripts": helper_scripts,
                        "version": seed.version,
                        "tenant_id": DEFAULT_TENANT_ID,
                    }
                    break

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.GET_SKILL.value,
            project_id=DEFAULT_PROJECT_SLUG,
            tenant_id=tenant_id,
            args_payload={"slug": clean_slug},
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"slug={clean_slug} found={res_dict.get('found', False)}",
        )
        return res_dict

    @staticmethod
    def _build_cross_tenant_rejection(
        *,
        slug: str,
        component_type: str,
        scope: str,
        stack_tags: list[str],
        score: float,
    ) -> dict[str, Any]:
        """Формирует стандартизированный ответ отказа при попытке кросс-тенантной перезаписи slug."""
        return {
            "id": None,
            "slug": slug,
            "component_type": component_type,
            "scope": scope,
            "stack_tags": stack_tags,
            "status": ComponentStatus.REJECTED.value,
            "score": round(score, 3),
            "action": VerdictAction.DENY.value,
            "decided_by_tier": TENANT_ISOLATION_GUARD_TIER,
            "reason": CROSS_TENANT_OVERWRITE_REASON,
            "version": 1,
            "persisted": False,
        }

    @staticmethod
    def infer_skill_scope(stack_tags: Sequence[str] | None) -> str:
        """Определяет область видимости публикуемого навыка (`domain` или `global`) по тегам стека."""
        if stack_tags and any(
            t.strip().lower() == ScopeType.DOMAIN.value
            for t in stack_tags
            if t.strip()
        ):
            return ScopeType.DOMAIN.value
        return ScopeType.GLOBAL.value

    async def probe_harness_candidate(
        self,
        *,
        component_type: str,
        slug: str,
        title: str,
        description: str,
        content: str,
        scope: str = ScopeType.GLOBAL.value,
        stack_tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Выполняет валидацию, проверку прав на `slug` и фазу `HARNESS_PROBE` без записи в БД."""
        tenant_id = self._resolve_tenant_id()
        clean_project_id = project_id.strip()
        comp_type = ComponentType(component_type)
        comp_scope = ScopeType(scope)
        clean_slug = slug.strip()
        clean_title = title.strip()
        clean_description = description.strip()
        clean_content = content.strip()
        tags = list(normalize_stack_tags(stack_tags))
        meta_payload = dict(metadata or {})

        if self._db is not None and self._db.is_connected:
            existing_owner = await self._db.pool.fetchval(
                SELECT_COMPONENT_TENANT_SQL,
                clean_slug,
            )
            if existing_owner is not None and str(existing_owner) != tenant_id:
                return {
                    "probed_approved": False,
                    "result": self._build_cross_tenant_rejection(
                        slug=clean_slug,
                        component_type=comp_type.value,
                        scope=comp_scope.value,
                        stack_tags=tags,
                        score=0.0,
                    ),
                }

        eval_request = DecisionRequest(
            domain=DecisionDomain.HARNESS_PROBE,
            workspace_path=clean_project_id,
            stack_tags=tags,
            payload={
                "slug": clean_slug,
                "component_type": comp_type.value,
                "title": clean_title,
                "description": clean_description,
                "content": clean_content,
                "scope": comp_scope.value,
                "metadata": meta_payload,
            },
        )
        resolution = await self._engine.evaluate(eval_request)
        score = float(
            resolution.score
            if resolution.score is not None
            else resolution.confidence
        )

        if resolution.action != VerdictAction.ALLOW:
            return {
                "probed_approved": False,
                "result": {
                    "id": None,
                    "slug": clean_slug,
                    "component_type": comp_type.value,
                    "scope": comp_scope.value,
                    "stack_tags": tags,
                    "status": ComponentStatus.REJECTED.value,
                    "score": round(score, 3),
                    "action": resolution.action.value,
                    "decided_by_tier": resolution.decided_by_tier,
                    "reason": resolution.reason,
                    "version": 1,
                    "persisted": False,
                },
            }

        return {
            "probed_approved": True,
            "prepared": {
                "tenant_id": tenant_id,
                "clean_project_id": clean_project_id,
                "component_type": comp_type.value,
                "scope": comp_scope.value,
                "slug": clean_slug,
                "title": clean_title,
                "description": clean_description,
                "content": clean_content,
                "stack_tags": tags,
                "meta_payload": meta_payload,
                "score": score,
                "action": resolution.action.value,
                "decided_by_tier": resolution.decided_by_tier,
                "reason": resolution.reason,
            },
        }

    async def commit_propose_harness_edit(
        self,
        prepared: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Завершает фазу `Compose`: векторизует одобренный компонент, пишет в БД и сбрасывает Redis-кэш."""
        tenant_id = str(prepared["tenant_id"])
        clean_project_id = str(prepared["clean_project_id"])
        comp_type_val = str(prepared["component_type"])
        comp_scope_val = str(prepared["scope"])
        clean_slug = str(prepared["slug"])
        clean_title = str(prepared["title"])
        clean_description = str(prepared["description"])
        clean_content = str(prepared["content"])
        tags = list(prepared["stack_tags"])
        meta_payload = dict(prepared["meta_payload"])
        score = float(prepared["score"])
        action_val = str(prepared["action"])
        decided_by_tier = str(prepared["decided_by_tier"])
        reason = str(prepared["reason"])

        component_id: str | None = None
        version = 1
        persisted = False

        if self._db is not None and self._db.is_connected:
            doc_text = f"{clean_title}\n{clean_description}"
            vec = await self._embedding_client.embed_text(
                doc_text,
                task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
                title=clean_title,
            )
            vec_literal = format_pgvector(vec)

            row = await self._db.pool.fetchrow(
                UPSERT_HARNESS_COMPONENT_SQL,
                clean_slug,
                comp_type_val,
                comp_scope_val,
                tags,
                clean_title,
                clean_description,
                clean_content,
                json.dumps(meta_payload, ensure_ascii=False),
                ComponentStatus.COMPOSED.value,
                score,
                clean_project_id or None,
                vec_literal,
                tenant_id,
            )
            if row is None:
                return self._build_cross_tenant_rejection(
                    slug=clean_slug,
                    component_type=comp_type_val,
                    scope=comp_scope_val,
                    stack_tags=tags,
                    score=score,
                )

            component_id = str(row["id"]) if row.get("id") is not None else None
            version = int(row["version"]) if row.get("version") is not None else 1
            persisted = True

            if self._redis is not None and self._redis.is_connected:
                await self._redis.invalidate_rules_cache(tags)

        return {
            "id": component_id,
            "slug": clean_slug,
            "component_type": comp_type_val,
            "scope": comp_scope_val,
            "stack_tags": tags,
            "status": ComponentStatus.COMPOSED.value,
            "score": round(score, 3),
            "action": action_val,
            "decided_by_tier": decided_by_tier,
            "reason": reason,
            "version": version,
            "persisted": persisted,
        }

    async def propose_harness_edit(
        self,
        component_type: str,
        slug: str,
        title: str,
        description: str,
        content: str,
        scope: str = ScopeType.GLOBAL.value,
        stack_tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        project_id: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Проводит кандидата через `HARNESS_PROBE` и при наличии `confirmed=True` сохраняет в БД."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        probe = await self.probe_harness_candidate(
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
            result = dict(probe["result"])
        elif not confirmed:
            prepared = probe["prepared"]
            result = build_confirmation_fallback_payload(
                slug=str(prepared["slug"]),
                component_type=str(prepared["component_type"]),
                title=str(prepared["title"]),
                scope=str(prepared["scope"]),
                stack_tags=list(prepared["stack_tags"]),
                probe_score=float(prepared["score"]),
                probe_reason=str(prepared["reason"]),
            )
        else:
            result = await self.commit_propose_harness_edit(probe["prepared"])

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.PROPOSE_HARNESS_EDIT.value,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=tenant_id,
            args_payload={
                "slug": slug,
                "component_type": component_type,
                "title": title,
                "scope": scope,
                "stack_tags": stack_tags or [],
                "project_id": project_id,
                "confirmed": confirmed,
            },
            result_payload=result,
            start_t=start_t,
            summary_note=f"status={result.get('status')} score={result.get('score')}",
        )
        return result

    async def publish_skill(
        self,
        slug: str,
        description: str,
        instructions_md: str,
        stack_tags: list[str] | None = None,
        helper_scripts: dict[str, str] | None = None,
        project_id: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Публикует переиспользуемый навык (`SKILL.md` + скрипты) через `HARNESS_PROBE` и подтверждение."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        inferred_scope = self.infer_skill_scope(stack_tags)
        probe = await self.probe_harness_candidate(
            component_type=ComponentType.SKILL.value,
            slug=slug,
            title=slug,
            description=description,
            content=instructions_md,
            scope=inferred_scope,
            stack_tags=stack_tags,
            metadata={"helper_scripts": dict(helper_scripts or {})},
            project_id=project_id,
        )
        if not probe["probed_approved"]:
            result = dict(probe["result"])
        elif not confirmed:
            prepared = probe["prepared"]
            result = build_confirmation_fallback_payload(
                slug=str(prepared["slug"]),
                component_type=str(prepared["component_type"]),
                title=str(prepared["title"]),
                scope=str(prepared["scope"]),
                stack_tags=list(prepared["stack_tags"]),
                probe_score=float(prepared["score"]),
                probe_reason=str(prepared["reason"]),
            )
        else:
            result = await self.commit_propose_harness_edit(probe["prepared"])

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.PUBLISH_SKILL.value,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=tenant_id,
            args_payload={
                "slug": slug,
                "description": description,
                "stack_tags": stack_tags or [],
                "project_id": project_id,
                "confirmed": confirmed,
            },
            result_payload=result,
            start_t=start_t,
            summary_note=f"status={result.get('status')} score={result.get('score')}",
        )
        return result

    async def query_context_graph(
        self,
        project_id: str = "",
        node_id: str = "",
        depth: int = DEFAULT_SUBGRAPH_DEPTH,
    ) -> dict[str, Any]:
        """Извлекает подграф окрестности узла `node_id` радиуса `depth` строго из PostgreSQL + `nx.DiGraph`."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_project_id = project_id.strip()
        clean_node_id = node_id.strip()
        effective_depth = max(0, int(depth))

        if self._db is None or not self._db.is_connected:
            res_dict: dict[str, Any] = {
                "error": "PostgreSQL is not connected",
                "is_valid": False,
                "root_node_id": clean_node_id or None,
                "depth": effective_depth,
                "project_id": clean_project_id,
                "nodes": [],
                "edges": [],
            }
        else:
            rows = await self._db.pool.fetch(
                SELECT_CLOUD_CONTEXT_NODES_SQL,
                tenant_id,
                clean_project_id,
            )
            graph, nodes, validation = _build_cloud_context_graph(rows)

            if clean_node_id and clean_node_id not in nodes:
                res_dict = {
                    "error": f"Context graph node '{clean_node_id}' not found",
                    "is_valid": False,
                    "root_node_id": clean_node_id,
                    "depth": effective_depth,
                    "project_id": clean_project_id,
                    "nodes": [],
                    "edges": [],
                    "validation": validation.model_dump(mode="json"),
                }
            elif not clean_node_id:
                ordered_nodes = [nodes[nid] for nid in sorted(nodes)]
                all_edges = [
                    GraphEdge(
                        source=str(source),
                        target=str(target),
                        relation=ContextRelationType(str(edge_data["relation"])),
                    )
                    for source, target, edge_data in sorted(
                        graph.edges(data=True),
                        key=lambda item: (str(item[0]), str(item[1])),
                    )
                ]
                subgraph = SubgraphQueryResult(
                    root_node_id=None,
                    depth=effective_depth,
                    nodes=ordered_nodes,
                    edges=all_edges,
                    validation=validation,
                )
                res_dict = subgraph.model_dump(mode="json")
                res_dict["project_id"] = clean_project_id
                res_dict["is_valid"] = validation.is_valid
            else:
                ego_nodes = nx.ego_graph(
                    graph.to_undirected(),
                    clean_node_id,
                    radius=effective_depth,
                ).nodes
                induced_subgraph = graph.subgraph(ego_nodes)
                neighbor_ids = sorted(
                    str(nid) for nid in induced_subgraph.nodes if str(nid) != clean_node_id
                )
                ordered_ids = [clean_node_id, *neighbor_ids]
                subgraph_nodes = [nodes[nid] for nid in ordered_ids if nid in nodes]
                subgraph_edges = [
                    GraphEdge(
                        source=str(source),
                        target=str(target),
                        relation=ContextRelationType(str(edge_data["relation"])),
                    )
                    for source, target, edge_data in sorted(
                        induced_subgraph.edges(data=True),
                        key=lambda item: (str(item[0]), str(item[1])),
                    )
                ]
                subgraph = SubgraphQueryResult(
                    root_node_id=clean_node_id,
                    depth=effective_depth,
                    nodes=subgraph_nodes,
                    edges=subgraph_edges,
                    validation=validation,
                )
                res_dict = subgraph.model_dump(mode="json")
                res_dict["project_id"] = clean_project_id
                res_dict["is_valid"] = validation.is_valid

        nodes_count = len(res_dict.get("nodes") or [])
        await self._record_mcp_telemetry(
            tool_name=MCPToolName.QUERY_CONTEXT_GRAPH.value,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=tenant_id,
            args_payload={
                "project_id": clean_project_id,
                "node_id": clean_node_id,
                "depth": effective_depth,
            },
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"nodes={nodes_count} valid={res_dict.get('is_valid', False)}",
        )
        return res_dict

    async def upsert_context_node(
        self,
        entity_class: str,
        node_id: str,
        name: str,
        files: list[str],
        body_md: str,
        trace_note: str,
        project_id: str = DEFAULT_PROJECT_SLUG,
        stack: list[str] | None = None,
        depends_on: list[str] | None = None,
        implements: list[str] | None = None,
        governed_by: list[str] | None = None,
        status: str = ContextEntityStatus.ACTIVE.value,
        conversation_id: str = "",
    ) -> dict[str, Any]:
        """Атомарно создаёт или обновляет узел Контекстного Графа в PostgreSQL с записью в `AI Traces`."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_project_slug = project_id.strip() or DEFAULT_PROJECT_SLUG
        clean_node_id = node_id.strip()
        comp_class = ContextEntityClass(entity_class)
        comp_status = ContextEntityStatus(status)

        if self._db is None or not self._db.is_connected:
            res_dict: dict[str, Any] = {
                "persisted": False,
                "error": "PostgreSQL is not connected",
                "project_id": clean_project_slug,
                "node_id": clean_node_id,
            }
            await self._record_mcp_telemetry(
                tool_name=MCPToolName.UPSERT_CONTEXT_NODE.value,
                project_id=clean_project_slug,
                tenant_id=tenant_id,
                args_payload={
                    "project_id": clean_project_slug,
                    "node_id": clean_node_id,
                    "entity_class": comp_class.value,
                    "name": name,
                },
                result_payload=res_dict,
                start_t=start_t,
                summary_note="pg=disconnected persisted=False",
            )
            return res_dict

        # Валидируем frontmatter до записи в БД, чтобы не создавать осиротевший проект при ошибке схемы
        frontmatter = ContextNodeFrontmatter.model_validate(
            {
                "class": comp_class,
                "id": clean_node_id,
                "name": name.strip(),
                "status": comp_status,
                "stack": list(stack or []),
                "files": list(files),
                "depends_on": list(depends_on or []),
                "implements": list(implements or []),
                "governed_by": list(governed_by or []),
            }
        )

        proj_row = await self._db.pool.fetchrow(
            SELECT_PROJECT_BY_SLUG_SQL,
            tenant_id,
            clean_project_slug,
        )
        if proj_row is None:
            proj_row = await self._db.pool.fetchrow(
                INSERT_CLOUD_PROJECT_SQL,
                tenant_id,
                clean_project_slug,
                self._settings.default_agent.value,
                list(normalize_stack_tags(stack)),
            )
        project_uuid = proj_row["id"] if proj_row is not None else None

        existing_content = await self._db.pool.fetchval(
            SELECT_EXISTING_CLOUD_NODE_CONTENT_SQL,
            tenant_id,
            clean_project_slug,
            clean_node_id,
        )
        existing_traces: list[str] = []
        if isinstance(existing_content, str) and existing_content.strip():
            try:
                _, existing_body = split_frontmatter_and_body(existing_content)
                existing_traces = _extract_existing_trace_lines(existing_body)
            except (ValueError, TypeError):
                existing_traces = []

        today_str = datetime.now(UTC).date().isoformat()
        trace_entry = f"- {today_str}: {trace_note.strip()}"
        merged_body = _merge_body_with_ai_traces(body_md, existing_traces, trace_entry)

        rendered_md = _render_node_markdown(frontmatter, merged_body)
        content_hash = compute_normalized_content_hash(rendered_md)

        vec = await self._embedding_client.embed_text(
            f"{clean_node_id}\n{rendered_md[:MAX_NODE_EMBED_CHARS]}",
            task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
            title=clean_node_id,
        )
        vec_literal = format_pgvector(vec)

        rel_path = f".context/entities/{ENTITY_CLASS_TO_FOLDER[comp_class].value}/{clean_node_id}.md"
        cloud_ws = f"cloud://{tenant_id}/{clean_project_slug}"

        await self._db.pool.execute(
            UPSERT_CLOUD_CONTEXT_NODE_SQL,
            project_uuid,
            tenant_id,
            clean_project_slug,
            cloud_ws,
            rel_path,
            clean_node_id,
            comp_class.value,
            rendered_md,
            content_hash,
            vec_literal,
        )

        clean_conv = conversation_id.strip()
        if clean_conv and self._redis is not None and self._redis.is_connected:
            try:
                await self._redis.set_session_meta_field(
                    clean_conv,
                    SessionMetaField.CONTEXT_UPDATED,
                    RedisFlag.TRUE.value,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed to update session context flag in Redis: %s", exc)

        all_rows = await self._db.pool.fetch(
            SELECT_CLOUD_CONTEXT_NODES_SQL,
            tenant_id,
            clean_project_slug,
        )
        _, _, validation = _build_cloud_context_graph(all_rows)
        node = ContextNode(
            frontmatter=frontmatter,
            body_md=merged_body.strip(),
            relative_path=rel_path,
        )
        res_dict = {
            "node": node.model_dump(mode="json"),
            "validation": validation.model_dump(mode="json"),
            "persisted": True,
            "project_id": clean_project_slug,
        }
        await self._record_mcp_telemetry(
            tool_name=MCPToolName.UPSERT_CONTEXT_NODE.value,
            project_id=clean_project_slug,
            tenant_id=tenant_id,
            args_payload={
                "project_id": clean_project_slug,
                "node_id": clean_node_id,
                "entity_class": comp_class.value,
                "name": name,
                "files": files,
            },
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"upserted node={clean_node_id} valid={validation.is_valid}",
        )
        return res_dict

    async def get_factory_status(
        self,
        project_id: str = "",
    ) -> dict[str, Any]:
        """Возвращает агрегированную диагностику БД, Redis, провайдеров Tier 2 и облачного графа для тенанта."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        clean_project_id = project_id.strip()
        db = self._db
        redis_store = self._redis
        postgres_connected = await db.check_health() if db is not None else False
        redis_connected = (
            await redis_store.check_health() if redis_store is not None else False
        )

        counts: dict[str, int] = {
            "projects": 0,
            "harness_components": 0,
            "memories": 0,
            "hook_events": 0,
            "session_compactions": 0,
            "project_context_nodes": 0,
        }
        if db is not None and db.is_connected:
            for table_name in tuple(counts):
                try:
                    if table_name == "harness_components":
                        val = await db.pool.fetchval(
                            f"SELECT COUNT(*) FROM {table_name} WHERE tenant_id IN ($1, $2)",
                            tenant_id,
                            DEFAULT_TENANT_ID,
                        )
                    else:
                        val = await db.pool.fetchval(
                            f"SELECT COUNT(*) FROM {table_name} WHERE tenant_id = $1",
                            tenant_id,
                        )
                    counts[table_name] = int(val or 0)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Count query failed for %s: %s", table_name, exc)

        providers_payload: list[dict[str, Any]]
        if tenant_id == DEFAULT_TENANT_ID:
            provider_views = await self._provider_pool.list_providers()
            providers_payload = [v.model_dump(mode="json") for v in provider_views]
        elif db is not None and db.is_connected:
            prov_rows = await db.pool.fetch(SELECT_TENANT_PROVIDERS_SQL, tenant_id)
            providers_payload = [self._format_tenant_provider_row(r) for r in prov_rows]
        else:
            providers_payload = []

        context_summary: dict[str, Any] | None = None
        if clean_project_id and db is not None and db.is_connected:
            ctx_rows = await db.pool.fetch(
                SELECT_CLOUD_CONTEXT_NODES_SQL,
                tenant_id,
                clean_project_id,
            )
            if ctx_rows:
                _, _, report = _build_cloud_context_graph(ctx_rows)
                context_summary = report.model_dump(mode="json")

        res_dict = {
            "service": self._settings.app_name,
            "version": self._settings.version,
            "tenant_id": tenant_id,
            "postgres_connected": postgres_connected,
            "redis_connected": redis_connected,
            "embedding_client": self._embedding_client.get_status(),
            "antigravity_sdk": self._antigravity_sdk.get_status(),
            "decision_providers": providers_payload,
            "database_counts": counts,
            "context_graph": context_summary,
        }
        await self._record_mcp_telemetry(
            tool_name=MCPToolName.GET_FACTORY_STATUS.value,
            project_id=self._resolve_project_slug(project_id),
            tenant_id=tenant_id,
            args_payload={"project_id": clean_project_id},
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"pg={postgres_connected} redis={redis_connected}",
        )
        return res_dict

    @staticmethod
    def _format_tenant_provider_row(row: Mapping[str, Any]) -> dict[str, Any]:
        """Преобразует строку `decision_providers` в безопасный DTO без передачи `api_key`."""
        return {
            "name": str(row["name"]),
            "dialect": str(row["dialect"]),
            "base_url": str(row["base_url"]),
            "model": str(row["model"]),
            "priority": int(row["priority"]),
            "timeout_ms": int(row["timeout_ms"]),
            "enabled": bool(row["enabled"]),
            "metadata": _parse_json_mapping(row.get("metadata")),
        }

    async def manage_decision_providers(
        self,
        action: str = PROVIDER_ACTION_LIST,
        name: str = "",
        priority: int | None = None,
        enabled: bool | None = None,
        reset_circuit: bool = False,
    ) -> dict[str, Any]:
        """Управляет провайдерами Tier 2 в рантайме (`list` или `update`) строго в пределах тенанта без утечки API-ключей."""
        start_t = time.perf_counter()
        tenant_id = self._resolve_tenant_id()
        normalized_action = action.strip().lower()
        res_dict: dict[str, Any]

        if tenant_id == DEFAULT_TENANT_ID:
            if normalized_action == PROVIDER_ACTION_LIST:
                views = await self._provider_pool.list_providers()
                res_dict = {
                    "action": PROVIDER_ACTION_LIST,
                    "count": len(views),
                    "providers": [v.model_dump(mode="json") for v in views],
                }
            elif normalized_action == PROVIDER_ACTION_UPDATE:
                clean_name = name.strip()
                if not clean_name:
                    res_dict = {
                        "action": PROVIDER_ACTION_UPDATE,
                        "updated": False,
                        "error": "Provider 'name' is required for update action.",
                    }
                else:
                    updated = await self._provider_pool.update_provider(
                        clean_name,
                        priority=priority,
                        enabled=enabled,
                        reset_circuit=reset_circuit,
                    )
                    if updated is None:
                        res_dict = {
                            "action": PROVIDER_ACTION_UPDATE,
                            "updated": False,
                            "error": f"Provider '{clean_name}' not found.",
                        }
                    else:
                        res_dict = {
                            "action": PROVIDER_ACTION_UPDATE,
                            "updated": True,
                            "provider": updated.model_dump(mode="json"),
                        }
            else:
                res_dict = {
                    "action": normalized_action,
                    "updated": False,
                    "error": (
                        f"Unsupported action '{action}'. Use '{PROVIDER_ACTION_LIST}' or '{PROVIDER_ACTION_UPDATE}'."
                    ),
                }
        else:
            if normalized_action == PROVIDER_ACTION_LIST:
                if self._db is not None and self._db.is_connected:
                    rows = await self._db.pool.fetch(SELECT_TENANT_PROVIDERS_SQL, tenant_id)
                    providers = [self._format_tenant_provider_row(r) for r in rows]
                else:
                    providers = []
                res_dict = {
                    "action": PROVIDER_ACTION_LIST,
                    "count": len(providers),
                    "providers": providers,
                }
            elif normalized_action == PROVIDER_ACTION_UPDATE:
                clean_name = name.strip()
                if not clean_name:
                    res_dict = {
                        "action": PROVIDER_ACTION_UPDATE,
                        "updated": False,
                        "error": "Provider 'name' is required for update action.",
                    }
                elif self._db is None or not self._db.is_connected:
                    res_dict = {
                        "action": PROVIDER_ACTION_UPDATE,
                        "updated": False,
                        "error": "PostgreSQL is not connected",
                    }
                else:
                    updated_row = await self._db.pool.fetchrow(
                        UPDATE_TENANT_PROVIDER_SQL,
                        tenant_id,
                        clean_name,
                        priority,
                        enabled,
                    )
                    if updated_row is None:
                        res_dict = {
                            "action": PROVIDER_ACTION_UPDATE,
                            "updated": False,
                            "error": f"Provider '{clean_name}' not found.",
                        }
                    else:
                        if reset_circuit and self._redis is not None and self._redis.is_connected:
                            await self._provider_pool._clear_circuit(clean_name)
                        res_dict = {
                            "action": PROVIDER_ACTION_UPDATE,
                            "updated": True,
                            "provider": self._format_tenant_provider_row(updated_row),
                        }
            else:
                res_dict = {
                    "action": normalized_action,
                    "updated": False,
                    "error": (
                        f"Unsupported action '{action}'. Use '{PROVIDER_ACTION_LIST}' or '{PROVIDER_ACTION_UPDATE}'."
                    ),
                }

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.MANAGE_DECISION_PROVIDERS.value,
            project_id=DEFAULT_PROJECT_SLUG,
            tenant_id=tenant_id,
            args_payload={
                "action": action,
                "name": name,
                "priority": priority,
                "enabled": enabled,
                "reset_circuit": reset_circuit,
            },
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"action={normalized_action}",
        )
        return res_dict

    async def run_maintenance(
        self,
        retention_days: int = DEFAULT_HOOK_RETENTION_DAYS,
        deduplicate_compactions: bool = True,
        vacuum_full: bool = False,
        wait_for_completion: bool = False,
        task_manager: TaskManager | None = None,
    ) -> dict[str, Any]:
        """Запускает обслуживание БД (синхронно при `wait_for_completion=True` или как MCP Task)."""
        start_t = time.perf_counter()
        auth_ctx = get_current_auth_context(
            default_tenant_id=self._settings.default_tenant_id,
        )
        tenant_id = auth_ctx.tenant_id

        if auth_ctx.auth_mode == AuthMode.OAUTH and not auth_ctx.has_scope(ADMIN_SCOPE):
            res_dict: dict[str, Any] = {
                "status": "forbidden",
                "error": "Scope 'mcp:admin' is required for global DB maintenance",
            }
        else:
            safe_retention = max(1, int(retention_days))

            async def _execute_maintenance() -> dict[str, Any]:
                svc = HarnessMaintenanceService(
                    db=self._db,
                    redis=self._redis,
                    retention_days=safe_retention,
                )
                report = await svc.run_deterministic_maintenance(
                    retention_days=safe_retention,
                    deduplicate_compactions=deduplicate_compactions,
                    vacuum_full=vacuum_full,
                )
                return {
                    "status": "completed",
                    "report": report.model_dump(mode="json"),
                }

            if not wait_for_completion and task_manager is not None:
                res_dict = await task_manager.create_and_start(
                    tenant_id=tenant_id,
                    tool_name=MCPToolName.RUN_MAINTENANCE.value,
                    coro_factory=_execute_maintenance,
                )
            else:
                res_dict = await _execute_maintenance()

        await self._record_mcp_telemetry(
            tool_name=MCPToolName.RUN_MAINTENANCE.value,
            project_id=DEFAULT_PROJECT_SLUG,
            tenant_id=tenant_id,
            args_payload={
                "retention_days": retention_days,
                "deduplicate_compactions": deduplicate_compactions,
                "vacuum_full": vacuum_full,
                "wait_for_completion": wait_for_completion,
            },
            result_payload=res_dict,
            start_t=start_t,
            summary_note=f"status={res_dict.get('status')}",
        )
        return res_dict


__all__ = [
    "DEFAULT_PROJECT_SLUG",
    "DEFAULT_SEARCH_MEMORY_LIMIT",
    "PROVIDER_ACTION_LIST",
    "PROVIDER_ACTION_UPDATE",
    "SELECT_CLOUD_CONTEXT_NODES_SQL",
    "SELECT_SKILL_BY_SLUG_SQL",
    "UPSERT_CLOUD_CONTEXT_NODE_SQL",
    "UPSERT_HARNESS_COMPONENT_SQL",
    "CoopMCPToolService",
]
