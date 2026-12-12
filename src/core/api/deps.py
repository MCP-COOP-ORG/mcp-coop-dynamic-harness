"""Провайдеры зависимостей и резолверы проектного контекста из `request.app.state` (Layer 2: FastAPI Core API).

Обеспечивает динамическое разрешение сервисов (`DecisionEngine`, `HookScriptDispatcher`,
`CompactionArchiveStore`) из состояния приложения на каждый HTTP-запрос, гидратацию тегов стека
и пер-проектных оверрайдов из пэйлоада хука или облачной таблицы `projects` (без локальной ФС),
а также асинхронный аудит вызовов жизненных хуков и MCP-инструментов в таблицу `hook_events`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict

from src.core.auth.models import get_current_auth_context, resolve_auth_context_from_request
from src.core.config import DEFAULT_TENANT_ID, CoreSettings, get_settings
from src.core.db import CompactionArchiveStore, PostgresDatabase, RedisSessionStore
from src.core.decision import (
    COMMAND_ARG_KEYS,
    CanonicalHookInput,
    DecisionEngine,
    RuntimeProviderPool,
)
from src.core.enums import ComponentStatus, ComponentType, ScopeType, VerdictAction
from src.core.graph import WorkspaceSyncEngine
from src.core.harness import (
    DEFAULT_LOCALHOST_HOST,
    MCP_HTTP_PATH,
    HarnessCompiler,
    HarnessConsolidator,
    HookScriptDispatcher,
    ProjectHarnessOverrides,
    normalize_stack_tags,
    resolve_effective_stack_tags,
)
from src.core.harness.script_runner import ACTION_PRECEDENCE
from src.core.services import AntigravitySDKService, EmbeddingClient
from src.core.telemetry import FILE_WRITE_INTENT_TOOLS, SENSITIVE_PATH_REGEX
from src.core.visualizer import VisualizerGraphService

logger = logging.getLogger("mcp_coop.core")

X_MCP_COOP_PROJECT_HEADER: str = "X-MCP-Coop-Project"
X_PROJECT_ID_FALLBACK_HEADER: str = "X-Project-ID"
X_MCP_COOP_CLIENT_HEADER: str = "X-MCP-Coop-Client"
THIN_PLUGIN_CLIENT_MARKER: str = "thin-plugin"
PROJECT_ID_MAX_CHARS: int = 128
MAX_CLOUD_INDEX_NODES: int = 50
REDACTED_FIELD_PLACEHOLDER: str = "***REDACTED***"
SENSITIVE_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"authorization", "access_token", "refresh_token", "api_key", "client_secret", "token"}
)

SELECT_CLOUD_PROJECT_CONTEXT_SQL: str = """
SELECT stack_tags, profile_overrides, project_slug
FROM projects
WHERE tenant_id = $1
  AND (
      ($2 <> '' AND (project_slug = $2 OR id::text = $2))
      OR ($3 <> '' AND workspace_path = $3)
  )
ORDER BY (project_slug = $2) DESC, last_synced_at DESC NULLS LAST
LIMIT 1
"""

SELECT_CLOUD_CONTEXT_INDEX_NODES_SQL: str = f"""
SELECT node_id, entity_class, content
FROM project_context_nodes
WHERE tenant_id = $1
  AND (
      ($2 <> '' AND (project_slug = $2 OR project_id::text = $2))
      OR ($3 <> '' AND workspace_path = $3)
  )
ORDER BY entity_class ASC, node_id ASC
LIMIT {MAX_CLOUD_INDEX_NODES}
"""

SELECT_TENANT_GUARDRAILS_SQL: str = """
SELECT slug, title, description, metadata, tenant_id
FROM harness_components
WHERE component_type = $1
  AND status = $2
  AND tenant_id IN ($3, 'default')
  AND NOT (slug = ANY($4::text[]))
ORDER BY (tenant_id = $3) DESC, score DESC, created_at ASC
"""

GUARDRAIL_ACTION_MAP: dict[str, VerdictAction] = {
    "allow": VerdictAction.ALLOW,
    "overwrite": VerdictAction.OVERWRITE,
    "ask": VerdictAction.ASK,
    "force_ask": VerdictAction.FORCE_ASK,
    "deny": VerdictAction.DENY,
}


class CloudGuardrailResult(BaseModel):
    """Результат проверки серверных облачных барьеров (`PreToolUse`) для тенанта."""

    model_config = ConfigDict(frozen=True)

    action: VerdictAction = VerdictAction.ALLOW
    reason: str | None = None
    overwrite_args: dict[str, Any] | None = None
    matched_slugs: tuple[str, ...] = ()


def _build_local_mcp_url(settings: CoreSettings) -> str:
    """Формирует локальный HTTP URL FastMCP-шлюза по порту из настроек ядра."""
    return f"http://{DEFAULT_LOCALHOST_HOST}:{settings.port}{MCP_HTTP_PATH}"


def _get_engine(request: Request) -> DecisionEngine:
    """Возвращает или лениво создаёт экземпляр `DecisionEngine` в `request.app.state`."""
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    compiler: HarnessCompiler | None = getattr(request.app.state, "compiler", None)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    engine: DecisionEngine | None = getattr(request.app.state, "decision_engine", None)
    if engine is not None:
        if db is not None and engine._db is not db:
            engine._db = db
        if redis_store is not None and engine._redis is not redis_store:
            engine._redis = redis_store
        if compiler is not None and engine._compiler is not compiler:
            engine._compiler = compiler
        if engine._embedding_client is None:
            engine._embedding_client = embedding_client
        return engine

    antigravity_sdk: AntigravitySDKService = getattr(
        request.app.state,
        "antigravity_sdk",
        None,
    ) or AntigravitySDKService(settings)
    request.app.state.antigravity_sdk = antigravity_sdk
    pool: RuntimeProviderPool = getattr(request.app.state, "provider_pool", None) or RuntimeProviderPool(
        db=db,
        redis=redis_store,
    )
    if db is not None and pool._db is not db:
        pool._db = db
    if redis_store is not None and pool._redis is not redis_store:
        pool._redis = redis_store
    request.app.state.provider_pool = pool
    engine = DecisionEngine(
        db=db,
        redis=redis_store,
        provider_pool=pool,
        compiler=compiler,
        embedding_client=embedding_client,
        antigravity_sdk=antigravity_sdk,
        max_consecutive_failures=settings.max_consecutive_cmd_failures,
    )
    request.app.state.decision_engine = engine
    return engine


def _get_script_dispatcher(request: Request) -> HookScriptDispatcher:
    """Возвращает или лениво создаёт экземпляр `HookScriptDispatcher` в `request.app.state`."""
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    dispatcher: HookScriptDispatcher | None = getattr(
        request.app.state,
        "script_dispatcher",
        None,
    )
    if dispatcher is not None:
        if db is not None and dispatcher._db is not db:
            dispatcher._db = db
        if redis_store is not None and dispatcher._redis is not redis_store:
            dispatcher._redis = redis_store
        if dispatcher._embedding_client is None:
            dispatcher._embedding_client = embedding_client
        return dispatcher

    dispatcher = HookScriptDispatcher(
        db=db,
        redis=redis_store,
        embedding_client=embedding_client,
    )
    request.app.state.script_dispatcher = dispatcher
    return dispatcher


def _get_compaction_store(request: Request) -> CompactionArchiveStore:
    """Возвращает или лениво создаёт экземпляр `CompactionArchiveStore` в `request.app.state`."""
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    store: CompactionArchiveStore | None = getattr(
        request.app.state,
        "compaction_store",
        None,
    )
    if store is not None:
        if db is not None and store._db is not db:
            store._db = db
        if store._embedding_client is None:
            store._embedding_client = embedding_client
        return store

    store = CompactionArchiveStore(
        db=db,
        embedding_client=embedding_client,
    )
    request.app.state.compaction_store = store
    return store


def _get_sync_engine(request: Request) -> WorkspaceSyncEngine:
    """Возвращает или лениво создаёт экземпляр `WorkspaceSyncEngine` в `request.app.state`."""
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    engine = _get_engine(request)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    sync_engine: WorkspaceSyncEngine | None = getattr(
        request.app.state,
        "sync_engine",
        None,
    )
    if sync_engine is not None:
        if db is not None and sync_engine._db is not db:
            sync_engine._db = db
        if redis_store is not None and sync_engine._redis is not redis_store:
            sync_engine._redis = redis_store
        if sync_engine._engine is not engine:
            sync_engine._engine = engine
        if sync_engine._embedding_client is None:
            sync_engine._embedding_client = embedding_client
        return sync_engine

    sync_engine = WorkspaceSyncEngine(
        db=db,
        redis=redis_store,
        engine=engine,
        embedding_client=embedding_client,
    )
    request.app.state.sync_engine = sync_engine
    return sync_engine


def _get_consolidator(request: Request) -> HarnessConsolidator:
    """Возвращает или лениво создаёт экземпляр `HarnessConsolidator` в `request.app.state`."""
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    engine = _get_engine(request)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    consolidator: HarnessConsolidator | None = getattr(
        request.app.state,
        "consolidator",
        None,
    )
    if consolidator is not None:
        if db is not None and consolidator._db is not db:
            consolidator._db = db
        if redis_store is not None and consolidator._redis is not redis_store:
            consolidator._redis = redis_store
        if consolidator._engine is not engine:
            consolidator._engine = engine
        if consolidator._embedding_client is None:
            consolidator._embedding_client = embedding_client
        return consolidator

    consolidator = HarnessConsolidator(
        db=db,
        redis=redis_store,
        engine=engine,
        embedding_client=embedding_client,
    )
    request.app.state.consolidator = consolidator
    return consolidator


def _get_visualizer_service(request: Request) -> VisualizerGraphService:
    """Возвращает или лениво создаёт экземпляр `VisualizerGraphService` в `request.app.state`.

    Зачем:
    - Предоставляет HTTP-эндпоинтам визуализатора (`routes_visualizer.py`) доступ к фасадному
      сервису построения топологии графа знаний и выполнения гибридного семантического поиска.
    - Обеспечивает корректную ре-инициализацию сервиса при смене или переподключении пула БД PostgreSQL.
    """
    settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    embedding_client: EmbeddingClient = getattr(
        request.app.state,
        "embedding_client",
        None,
    ) or EmbeddingClient(settings)
    request.app.state.embedding_client = embedding_client

    service: VisualizerGraphService | None = getattr(
        request.app.state,
        "visualizer_service",
        None,
    )
    if service is not None:
        if db is not None and service._db is not db:
            service = VisualizerGraphService(db=db, embedding_client=embedding_client)
            request.app.state.visualizer_service = service
        return service

    service = VisualizerGraphService(db=db, embedding_client=embedding_client)
    request.app.state.visualizer_service = service
    return service


def _resolve_auth_tenant_id(request: Request) -> str:
    """Извлекает `tenant_id` из проверенного `AuthContext` текущего запроса."""
    settings: CoreSettings | None = getattr(request.app.state, "settings", None)
    return resolve_auth_context_from_request(request, settings).tenant_id


def resolve_project_id_from_hook(
    request: Request,
    raw_payload: Mapping[str, Any],
    workspace_path: str = "",
) -> str:
    """Разрешает логический `project_id` из HTTP-заголовков, payload или базового имени пути (без ФС)."""
    for header_name in (X_MCP_COOP_PROJECT_HEADER, X_PROJECT_ID_FALLBACK_HEADER):
        header_val = str(request.headers.get(header_name) or "").strip()
        if header_val:
            return header_val[:PROJECT_ID_MAX_CHARS]

    for field_name in ("project_id", "projectId", "project_slug", "projectSlug"):
        raw_val = raw_payload.get(field_name)
        if isinstance(raw_val, str) and raw_val.strip():
            return raw_val.strip()[:PROJECT_ID_MAX_CHARS]

    clean_ws = workspace_path.strip()
    if clean_ws:
        leaf_name = PurePosixPath(clean_ws.replace("\\", "/").rstrip("/")).name.strip()
        if leaf_name:
            return leaf_name[:PROJECT_ID_MAX_CHARS]

    return ""


def _scope_conversation_id(tenant_id: str, conversation_id: str) -> str:
    """Формирует изолированный по тенанту ключ сессии Redis с сохранением обратной совместимости."""
    clean_conv = conversation_id.strip()
    clean_tenant = tenant_id.strip() or DEFAULT_TENANT_ID
    if clean_tenant == DEFAULT_TENANT_ID:
        return clean_conv
    return f"{clean_tenant}:{clean_conv}"


def _row_val(row: Any, key: str, default: Any = None) -> Any:
    """Безопасно извлекает значение поля из `asyncpg.Record` или словаря."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


async def _load_cloud_context_index_md(
    db: PostgresDatabase | None,
    *,
    tenant_id: str,
    project_id: str,
    workspace_path: str = "",
) -> str:
    """Подгружает карту Контекстного Графа из облачной таблицы `project_context_nodes` без чтения ФС."""
    clean_project = project_id.strip()
    clean_ws = workspace_path.strip()
    if db is None or not db.is_connected or (not clean_project and not clean_ws):
        return ""

    effective_tenant = tenant_id.strip() or DEFAULT_TENANT_ID
    try:
        rows = await db.pool.fetch(
            SELECT_CLOUD_CONTEXT_INDEX_NODES_SQL,
            effective_tenant,
            clean_project,
            clean_ws,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Cloud context index lookup failed for %s: %s", clean_project or clean_ws, exc)
        return ""

    if not rows or not isinstance(rows, Sequence):
        return ""

    lines: list[str] = [f"# Cloud Context Graph ({clean_project or 'project'})"]
    for row in rows:
        raw_node_id = _row_val(row, "node_id")
        if raw_node_id is None:
            continue
        node_id = str(raw_node_id).strip()
        if not node_id:
            continue
        entity_class = str(_row_val(row, "entity_class") or "Module").strip()
        content = str(_row_val(row, "content") or "")
        name_match = re.search(r"^name:\s*(.+)$", content, re.MULTILINE)
        node_name = name_match.group(1).strip().strip("\"'") if name_match else ""
        suffix = f" — {node_name}" if node_name else ""
        lines.append(f"- [[{node_id}]] ({entity_class}){suffix}")

    return "\n".join(lines) if len(lines) > 1 else ""


async def _resolve_project_context(
    db: PostgresDatabase | None,
    workspace_path: str,
    raw_payload: dict[str, Any],
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    project_id: str = "",
) -> tuple[tuple[str, ...], dict[str, Any]]:
    """Разрешает эффективные теги стека и оверрайды из пэйлоада или таблицы `projects` (без локальной ФС)."""
    explicit_tags = raw_payload.get("stack_tags") or raw_payload.get("stackTags")
    explicit_overrides = (
        raw_payload.get("profile_overrides")
        if "profile_overrides" in raw_payload
        else raw_payload.get("profileOverrides")
    )

    resolved_tags: tuple[str, ...] | None = (
        normalize_stack_tags([str(t) for t in explicit_tags])
        if isinstance(explicit_tags, list) and explicit_tags
        else None
    )
    resolved_overrides: dict[str, Any] | None = (
        dict(explicit_overrides)
        if isinstance(explicit_overrides, dict)
        else None
    )

    clean_project = project_id.strip()
    clean_ws = workspace_path.strip()
    effective_tenant = tenant_id.strip() or DEFAULT_TENANT_ID
    if (
        (resolved_tags is None or resolved_overrides is None)
        and (clean_project or clean_ws)
        and db is not None
        and db.is_connected
    ):
        try:
            row = await db.pool.fetchrow(
                SELECT_CLOUD_PROJECT_CONTEXT_SQL,
                effective_tenant,
                clean_project,
                clean_ws,
            )
            if row is not None:
                row_tags = _row_val(row, "stack_tags")
                if resolved_tags is None and row_tags:
                    resolved_tags = normalize_stack_tags(list(row_tags))
                raw_ov = _row_val(row, "profile_overrides")
                if resolved_overrides is None and raw_ov is not None:
                    parsed_ov = (
                        json.loads(raw_ov)
                        if isinstance(raw_ov, str)
                        else dict(raw_ov)
                    )
                    if isinstance(parsed_ov, dict) and parsed_ov:
                        resolved_overrides = parsed_ov
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Cloud project context lookup failed for tenant=%s project=%s: %s",
                effective_tenant,
                clean_project or clean_ws,
                exc,
            )

    final_overrides: dict[str, Any] = resolved_overrides or {}
    base_tags: tuple[str, ...] = resolved_tags or (ScopeType.GLOBAL.value,)
    if final_overrides:
        effective_tags = resolve_effective_stack_tags(
            base_tags,
            ProjectHarnessOverrides.from_mapping(final_overrides),
        )
        return effective_tags, final_overrides
    return base_tags, final_overrides


async def _resolve_project_stack_tags(
    db: PostgresDatabase | None,
    workspace_path: str,
    raw_payload: dict[str, Any],
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    project_id: str = "",
) -> tuple[str, ...]:
    """Определяет эффективные стековые теги проекта из пэйлоада хука или таблицы `projects` PostgreSQL."""
    stack_tags, _ = await _resolve_project_context(
        db,
        workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return stack_tags


async def evaluate_cloud_guardrails(
    db: PostgresDatabase | None,
    hook_in: CanonicalHookInput,
    *,
    profile_overrides: Mapping[str, Any] | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> CloudGuardrailResult:
    """Оценивает серверные правила защиты чувствительных путей и тенантные guardrails из БД."""
    tool_name = (hook_in.tool_name or "").strip()
    tool_lower = tool_name.lower()
    tool_args = hook_in.tool_args or {}

    target_path = ""
    for path_key in ("Path", "path", "file_path", "TargetFile"):
        raw_path = tool_args.get(path_key)
        if isinstance(raw_path, str) and raw_path.strip():
            target_path = raw_path.strip()
            break

    cmd_key = ""
    cmd_str = ""
    for key in COMMAND_ARG_KEYS:
        raw_cmd = tool_args.get(key)
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            cmd_key = key
            cmd_str = raw_cmd.strip()
            break

    best_action = VerdictAction.ALLOW
    best_reason: str | None = None
    best_overwrite: dict[str, Any] | None = None
    matched_slugs: list[str] = []

    normalized_target_path = target_path.replace("\\", "/") if target_path else ""
    if (
        tool_lower in FILE_WRITE_INTENT_TOOLS
        and normalized_target_path
        and SENSITIVE_PATH_REGEX.search(normalized_target_path)
    ):
        best_action = VerdictAction.ASK
        best_reason = (
            f"Target path '{target_path}' matches sensitive system/secret path policy; "
            "explicit user confirmation required."
        )
        matched_slugs.append("cloud-sensitive-path-guard")

    if db is not None and db.is_connected and tool_name:
        overrides = ProjectHarnessOverrides.from_mapping(profile_overrides)
        disabled_list = list(overrides.disabled_components)
        effective_tenant = tenant_id.strip() or DEFAULT_TENANT_ID
        try:
            rows = await db.pool.fetch(
                SELECT_TENANT_GUARDRAILS_SQL,
                ComponentType.GUARDRAIL.value,
                ComponentStatus.COMPOSED.value,
                effective_tenant,
                disabled_list,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Tenant guardrail lookup failed for tenant=%s: %s", effective_tenant, exc)
            rows = []

        if isinstance(rows, Sequence):
            target_str = cmd_str or target_path or json.dumps(dict(tool_args), ensure_ascii=False, sort_keys=True)
            for row in rows:
                raw_meta = _row_val(row, "metadata")
                if raw_meta is None and not isinstance(row, Mapping):
                    continue
                try:
                    meta: dict[str, Any] = (
                        json.loads(raw_meta)
                        if isinstance(raw_meta, str)
                        else dict(raw_meta or {})
                    )
                except (TypeError, ValueError):
                    continue

                matcher = str(meta.get("matcher") or ".*")
                try:
                    if not re.search(matcher, tool_name, re.IGNORECASE):
                        continue
                except re.error:
                    continue

                pattern = str(meta.get("pattern") or "").strip()
                if pattern:
                    try:
                        if not re.search(pattern, target_str, re.IGNORECASE):
                            continue
                    except re.error:
                        continue

                raw_action = str(meta.get("action") or "").strip().lower()
                candidate_action = GUARDRAIL_ACTION_MAP.get(raw_action)
                if candidate_action is None or candidate_action == VerdictAction.ALLOW:
                    continue

                candidate_overwrite: dict[str, Any] | None = None
                if candidate_action == VerdictAction.OVERWRITE:
                    replacement = meta.get("replacement")
                    if cmd_key and isinstance(replacement, str) and pattern:
                        candidate_overwrite = {
                            cmd_key: re.sub(pattern, replacement, cmd_str, flags=re.IGNORECASE)
                        }
                    elif isinstance(meta.get("overwrite_args"), Mapping):
                        candidate_overwrite = dict(meta["overwrite_args"])
                    if not candidate_overwrite:
                        continue

                slug = str(_row_val(row, "slug") or "tenant-guardrail").strip()
                matched_slugs.append(slug)

                if ACTION_PRECEDENCE[candidate_action] > ACTION_PRECEDENCE[best_action]:
                    best_action = candidate_action
                    best_reason = str(
                        meta.get("reason")
                        or _row_val(row, "description")
                        or _row_val(row, "title")
                        or f"Blocked by guardrail '{slug}'."
                    ).strip()
                    best_overwrite = candidate_overwrite

    return CloudGuardrailResult(
        action=best_action,
        reason=best_reason,
        overwrite_args=best_overwrite,
        matched_slugs=tuple(matched_slugs),
    )


DROP_LOGGED_PAYLOAD_KEYS: frozenset[str] = frozenset({"transcript_tail", "context_index_md"})
MAX_LOGGED_FIELD_CHARS: int = 1500
MAX_LOGGED_PROMPT_CHARS: int = 1200


def _sanitize_value(val: Any, *, key_name: str = "", depth: int = 0) -> Any:
    """Рекурсивно обрезает длинные поля и редактирует чувствительные auth-ключи перед записью в БД."""
    lower_key = key_name.strip().lower()
    if lower_key in SENSITIVE_PAYLOAD_KEYS:
        return REDACTED_FIELD_PLACEHOLDER
    if lower_key in ("lastuserinput", "prompt", "user_prompt") and isinstance(val, str):
        return val[:MAX_LOGGED_PROMPT_CHARS]
    if isinstance(val, str):
        return val[:MAX_LOGGED_FIELD_CHARS] + "...[truncated]" if len(val) > MAX_LOGGED_FIELD_CHARS else val
    if isinstance(val, dict):
        if depth < 3:
            return {
                sub_k: _sanitize_value(sub_v, key_name=str(sub_k), depth=depth + 1)
                for sub_k, sub_v in val.items()
            }
        return {
            sub_k: (
                REDACTED_FIELD_PLACEHOLDER
                if str(sub_k).strip().lower() in SENSITIVE_PAYLOAD_KEYS
                else "...[nested]"
            )
            for sub_k in val
        }
    if isinstance(val, list) and depth < 3:
        return [_sanitize_value(item, depth=depth + 1) for item in val]
    return val


def _sanitize_hook_payload_for_storage(raw_payload: dict[str, Any]) -> dict[str, Any]:
    """Удаляет тяжёлые дубли, маскирует auth-секреты и обрезает длинные поля перед записью в `hook_events`."""
    return {
        key: _sanitize_value(val, key_name=str(key), depth=0)
        for key, val in raw_payload.items()
        if key not in DROP_LOGGED_PAYLOAD_KEYS
    }


async def _log_hook_event(
    db: PostgresDatabase | None,
    hook_input: CanonicalHookInput,
    decision_payload: dict[str, Any],
    telemetry: dict[str, Any] | None = None,
    *,
    tenant_id: str | None = None,
    project_id: str = "",
) -> None:
    """Асинхронно фиксирует событие жизненного хука и принятый вердикт в таблице `hook_events`."""
    if db is None or not db.is_connected:
        return
    persisted_decision = (
        {"_telemetry": telemetry, **decision_payload}
        if telemetry is not None
        else decision_payload
    )
    compact_payload = _sanitize_hook_payload_for_storage(hook_input.raw_payload)
    effective_tenant = (tenant_id or get_current_auth_context().tenant_id).strip() or DEFAULT_TENANT_ID
    clean_project = project_id.strip()
    try:
        await db.pool.execute(
            """
            INSERT INTO hook_events (
                conversation_id, workspace_path, event_type, tool_name, payload, decision, tenant_id, project_id
            )
            VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8)
            """,
            hook_input.conversation_id,
            hook_input.workspace_path or clean_project or None,
            hook_input.event_type.value,
            hook_input.tool_name or None,
            json.dumps(compact_payload, ensure_ascii=False),
            json.dumps(persisted_decision, ensure_ascii=False),
            effective_tenant,
            clean_project,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Hook event audit log failed: %s", exc)


async def _log_mcp_tool_event(
    db: PostgresDatabase | None,
    *,
    tool_name: str,
    workspace_path: str,
    args_payload: dict[str, Any],
    result_payload: dict[str, Any],
    telemetry: dict[str, Any],
    tenant_id: str | None = None,
    project_id: str = "",
) -> None:
    """Асинхронно фиксирует вызов MCP-инструмента и его токен-телеметрию в таблице `hook_events`."""
    if db is None or not db.is_connected:
        return
    persisted_decision: dict[str, Any] = {
        "_telemetry": telemetry,
        "summary": telemetry.get("summary_note", ""),
        "ok": "error" not in result_payload,
    }
    compact_args = _sanitize_hook_payload_for_storage(args_payload)
    effective_tenant = (tenant_id or get_current_auth_context().tenant_id).strip() or DEFAULT_TENANT_ID
    clean_project = (project_id or workspace_path).strip()
    try:
        await db.pool.execute(
            """
            INSERT INTO hook_events (
                conversation_id, workspace_path, event_type, tool_name, payload, decision, tenant_id, project_id
            )
            VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8)
            """,
            "mcp",
            workspace_path or clean_project or None,
            "mcp-tool",
            tool_name,
            json.dumps(compact_args, ensure_ascii=False),
            json.dumps(persisted_decision, ensure_ascii=False),
            effective_tenant,
            clean_project,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("MCP tool event audit log failed: %s", exc)


__all__ = [
    "MAX_CLOUD_INDEX_NODES",
    "PROJECT_ID_MAX_CHARS",
    "REDACTED_FIELD_PLACEHOLDER",
    "SENSITIVE_PAYLOAD_KEYS",
    "THIN_PLUGIN_CLIENT_MARKER",
    "X_MCP_COOP_CLIENT_HEADER",
    "X_MCP_COOP_PROJECT_HEADER",
    "X_PROJECT_ID_FALLBACK_HEADER",
    "CloudGuardrailResult",
    "_build_local_mcp_url",
    "_get_compaction_store",
    "_get_consolidator",
    "_get_engine",
    "_get_script_dispatcher",
    "_get_sync_engine",
    "_get_visualizer_service",
    "_load_cloud_context_index_md",
    "_log_hook_event",
    "_log_mcp_tool_event",
    "_resolve_auth_tenant_id",
    "_resolve_project_context",
    "_resolve_project_stack_tags",
    "_scope_conversation_id",
    "evaluate_cloud_guardrails",
    "resolve_project_id_from_hook",
]
