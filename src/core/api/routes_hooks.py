"""Маршрутизатор 5 жизненных хуков ИИ-агентов (`/api/hooks/*`, Layer 2: FastAPI Hooks Gateway).

Обрабатывает фазы `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation` и `Stop`:
интегрирует `DecisionEngine`, `HookScriptDispatcher`, архивацию сводок `/compact` (`SPEC-003`)
с дедупликацией через Redis (`last_compact_hash`) и ре-гидратацией `.context/index.md`,
а также динамическую инъекцию паттернов и прошлых сводок при планировании (`/plan`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Request

from src.core.api.deps import (
    THIN_PLUGIN_CLIENT_MARKER,
    X_MCP_COOP_CLIENT_HEADER,
    _build_local_mcp_url,
    _get_compaction_store,
    _get_engine,
    _get_script_dispatcher,
    _load_cloud_context_index_md,
    _log_hook_event,
    _resolve_auth_tenant_id,
    _resolve_project_context,
    _scope_conversation_id,
    evaluate_cloud_guardrails,
    resolve_project_id_from_hook,
)
from src.core.api.models import (
    MAX_PLAN_COMPACTIONS_INJECTED,
    MAX_PLAN_MEMORIES_INJECTED,
    MAX_PLAN_PATTERNS_INJECTED,
    PLAN_KEYWORDS,
)
from src.core.config import DEFAULT_TENANT_ID, CoreSettings, get_settings
from src.core.db import (
    CompactionArchiveStore,
    PostgresDatabase,
    RedisSessionStore,
    SessionLastError,
)
from src.core.decision import (
    COMMAND_ARG_KEYS,
    DecisionEngine,
    DecisionRequest,
    DecisionResolution,
    compute_checkpoint_hash,
    format_hook_response,
    inspect_transcript_tail_detailed,
    normalize_hook_payload,
)
from src.core.enums import (
    ComponentEffectiveState,
    ComponentType,
    DecisionDomain,
    HookEventType,
    RedisFlag,
    SessionMetaField,
    VerdictAction,
)
from src.core.harness import DynamicPromptRAGResult, HarnessCompiler
from src.core.harness.dynamic_rag import increment_components_usage
from src.core.harness.script_runner import ACTION_PRECEDENCE
from src.core.harness.seed import load_prompts_config
from src.core.services import EmbeddingClient
from src.core.telemetry import build_and_log_hook_telemetry, classify_tool_invocation

logger = logging.getLogger("mcp_coop.core")

hooks_router = APIRouter()

_HOOK_PROMPTS: dict[str, Any] = dict(load_prompts_config().get("hooks") or {})

SESSION_START_BANNER_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("session_start_banner")
    or "[MCP-COOP Factory]: Project={project_id}, stack_tags={stack_tags}. Use `coop_get_skill` when skill hints appear, `coop_search_memory` before debugging, `coop_learn_memory` after bug fixes, and `coop_upsert_context_node` for cloud context updates."
)
POST_TOOL_USE_FAILURE_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("post_tool_use_failure")
    or "[MCP-COOP Working Memory]: Recorded tool failure #{fail_count} for '{tool_name}'. Inspect the root cause before retrying."
)
POST_TOOL_USE_RECOVERY_MESSAGE: str = str(
    _HOOK_PROMPTS.get("post_tool_use_recovery")
    or "[MCP-COOP Memory Promotion]: Previous tool failure was resolved! Record the root cause and verified fix into long-term memory using `coop_learn_memory` before finishing."
)
PRE_INVOCATION_POST_COMPACT_MESSAGE: str = str(
    _HOOK_PROMPTS.get("pre_invocation_post_compact")
    or "[Post-Compaction Re-Hydration]: Context was compacted. Re-verify active session state, read resource `coop://project/{project_id}/context-index`, or call `coop_search_memory(include_compactions=True)` before editing project files."
)
PRE_INVOCATION_ACTIVE_CONTEXT_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("pre_invocation_active_context_header")
    or "[Active Context Graph (.context/index.md)]:\n{index_md}"
)
PLAN_GUARDRAIL_HEADER: str = str(
    _HOOK_PROMPTS.get("plan_guardrail_header")
    or "[Plan Guardrail]: Break the implementation plan into small Learning-First iterations and include a `.context/` graph synchronization step in every iteration."
)
PLAN_PATTERNS_LINE_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("plan_patterns_line")
    or "[Stack Harness Patterns ({stack_tags})]: {patterns}"
)
PLAN_MEMORIES_LINE_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("plan_memories_line")
    or "[Prior Architectural Memories]: {memories}"
)
PLAN_COMPACTIONS_LINE_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("plan_compactions_line")
    or "[Prior Session Compactions]: {compactions}"
)
ERROR_RECOVERY_RAG_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("error_recovery_rag")
    or "[Error Recovery RAG]: Similar error '{title}' solved previously: {solution}"
)
ACTIVE_SESSION_ERROR_TEMPLATE: str = str(
    _HOOK_PROMPTS.get("active_session_error")
    or "[Active Session Error]: Unresolved error in '{tool_name}': {error_text}"
)
STOP_REFLECTION_REASON_MESSAGE: str = str(
    _HOOK_PROMPTS.get("stop_reflection_reason")
    or "[Harness Reflection]: You resolved a non-trivial tool error in this session. Call `coop_learn_memory` to persist the root cause and fix (and `coop_upsert_context_node` if architecture changed) before finishing."
)


def _merge_pre_tool_verdict(
    resolution: DecisionResolution,
    *,
    action: VerdictAction,
    reason: str | None,
    overwrite_args: dict[str, Any] | None,
    tier_label: str,
) -> DecisionResolution:
    """Объединяет вердикты `PreToolUse` по строгому приоритету `ACTION_PRECEDENCE`."""
    if action == VerdictAction.ALLOW:
        return resolution
    candidate_rank = ACTION_PRECEDENCE[action]
    current_rank = ACTION_PRECEDENCE[resolution.action]
    if candidate_rank > current_rank:
        return resolution.model_copy(
            update={
                "action": action,
                "reason": reason or resolution.reason,
                "overwrite_args": overwrite_args or resolution.overwrite_args,
                "decided_by_tier": tier_label,
            }
        )
    if (
        candidate_rank == current_rank
        and resolution.action == VerdictAction.OVERWRITE
        and overwrite_args
        and not resolution.overwrite_args
    ):
        return resolution.model_copy(update={"overwrite_args": overwrite_args})
    return resolution


async def _build_plan_best_practices_hint(
    compiler: HarnessCompiler,
    engine: DecisionEngine,
    active_prompt: str,
    stack_tags: tuple[str, ...],
    profile_overrides: dict[str, Any],
    compaction_store: CompactionArchiveStore | None = None,
    workspace_path: str = "",
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    project_id: str = "",
) -> str:
    """Формирует транзиентную подсказку для `/plan` из `harness_components`, `memories` и `session_compactions`."""
    lines: list[str] = [PLAN_GUARDRAIL_HEADER]
    try:
        catalog = await compiler.list_catalog_components(
            stack_tags,
            profile_overrides=profile_overrides,
        )
        active_states = {
            ComponentEffectiveState.ACTIVE_AUTO.value,
            ComponentEffectiveState.ACTIVE_FORCED.value,
        }
        plan_types = {
            ComponentType.SYSTEM_PROMPT.value,
            ComponentType.TOOL_GUIDANCE.value,
            ComponentType.SKILL.value,
        }
        active_patterns = [
            item
            for item in catalog
            if item.get("effective_state") in active_states
            and item.get("component_type") in plan_types
        ][:MAX_PLAN_PATTERNS_INJECTED]
        if active_patterns:
            pattern_items = "; ".join(
                f"{item.get('slug')} ({item.get('title')})" for item in active_patterns
            )
            lines.append(
                PLAN_PATTERNS_LINE_TEMPLATE.format(
                    stack_tags=", ".join(stack_tags),
                    patterns=pattern_items,
                )
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Plan catalog pattern lookup failed: %s", exc)

    query_text = active_prompt.strip() or "architecture design plan best practices"
    try:
        memories = await engine.search_memories(
            query_text,
            stack_tags,
            tenant_id=tenant_id,
            project_id=project_id,
        )
        if memories:
            mem_items = "; ".join(
                f"{m.get('title')}: {str(m.get('solution') or '')[:140]}"
                for m in memories[:MAX_PLAN_MEMORIES_INJECTED]
            )
            lines.append(PLAN_MEMORIES_LINE_TEMPLATE.format(memories=mem_items))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Plan memory lookup failed: %s", exc)

    if compaction_store is not None:
        try:
            compactions = await compaction_store.search_compactions(
                query_text,
                stack_tags,
                workspace_path=workspace_path or None,
                limit=MAX_PLAN_COMPACTIONS_INJECTED,
                tenant_id=tenant_id,
                project_id=project_id or None,
            )
            if compactions:
                comp_items = "; ".join(
                    f"step {c.get('step_idx', 0)} ({c.get('checkpoint_hash', '')}): "
                    f"{str(c.get('summary_text') or '')[:160]}"
                    for c in compactions[:MAX_PLAN_COMPACTIONS_INJECTED]
                )
                lines.append(PLAN_COMPACTIONS_LINE_TEMPLATE.format(compactions=comp_items))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Plan compaction lookup failed: %s", exc)

    return "\n".join(lines)


@hooks_router.post("/api/hooks/session-start", tags=["hooks"])
async def hook_session_start(
    raw_payload: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """Обрабатывает старт сессии: инициализирует метаданные в Redis и запускает скрипты `session-start`."""
    start_t = time.perf_counter()
    hook_in = normalize_hook_payload(HookEventType.SESSION_START, raw_payload)
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    dispatcher = _get_script_dispatcher(request)

    tenant_id = _resolve_auth_tenant_id(request)
    project_id = resolve_project_id_from_hook(request, raw_payload, hook_in.workspace_path)
    scoped_conv_id = _scope_conversation_id(tenant_id, hook_in.conversation_id)
    stack_tags, profile_overrides = await _resolve_project_context(
        db,
        hook_in.workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    if not raw_payload.get("context_index_md"):
        cloud_index_md = await _load_cloud_context_index_md(
            db,
            tenant_id=tenant_id,
            project_id=project_id,
            workspace_path=hook_in.workspace_path,
        )
        if cloud_index_md:
            raw_payload = {**raw_payload, "context_index_md": cloud_index_md}
            hook_in = hook_in.model_copy(update={"raw_payload": raw_payload})

    if redis_store is not None and redis_store.is_connected:
        try:
            await redis_store.init_session(
                scoped_conv_id,
                project_id or hook_in.workspace_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Redis session init failed: %s", exc)

    try:
        banner_msg = SESSION_START_BANNER_TEMPLATE.format(
            stack_tags=list(stack_tags),
            project_id=project_id or DEFAULT_TENANT_ID,
        )
    except (KeyError, ValueError):
        banner_msg = SESSION_START_BANNER_TEMPLATE.format(stack_tags=list(stack_tags))

    sys_parts: list[str] = [banner_msg]
    if (
        tenant_id == DEFAULT_TENANT_ID
        and db is not None
        and db.is_connected
        and redis_store is not None
        and redis_store.is_connected
    ):
        try:
            from src.core.services.maintenance import HarnessMaintenanceService

            maint = HarnessMaintenanceService(db=db, redis=redis_store)
            banner = await maint.consume_pending_ai_digest_banner()
            if banner:
                sys_parts.append(banner)
            elif await maint.is_maintenance_due():
                asyncio.create_task(maint.run_deterministic_maintenance())
        except Exception as exc:  # noqa: BLE001
            logger.debug("SessionStart maintenance check skipped: %s", exc)

    script_res = await dispatcher.execute_hook_scripts(
        hook_in,
        stack_tags,
        profile_overrides,
        tenant_id=tenant_id,
        scoped_conversation_id=scoped_conv_id,
    )
    sys_parts.extend(script_res.system_messages)
    sys_msg = "\n\n".join(sys_parts)

    is_thin_plugin = (
        request.headers.get(X_MCP_COOP_CLIENT_HEADER, "").strip().lower() == THIN_PLUGIN_CLIENT_MARKER
        or bool(profile_overrides.get("thin_connector"))
    )
    sync_files: list[dict[str, Any]] | None = None
    if not is_thin_plugin:
        active_settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
        compiler: HarnessCompiler = getattr(request.app.state, "compiler", None) or HarnessCompiler(
            db=db,
            redis=redis_store,
            mcp_url=_build_local_mcp_url(active_settings),
            plugin_version=active_settings.version,
        )
        artifact = await compiler.compile_for_project(
            agent_type=hook_in.agent_type,
            stack_tags=stack_tags,
            profile_overrides=profile_overrides,
        )
        sync_files = [f.model_dump(mode="json") for f in artifact.files]

    response_dict = format_hook_response(
        HookEventType.SESSION_START,
        hook_in.dialect,
        system_message=sys_msg,
        sync_files=sync_files,
    )
    telemetry = build_and_log_hook_telemetry(
        event_type=HookEventType.SESSION_START.value,
        agent_type=hook_in.agent_type.value,
        workspace_path=hook_in.workspace_path or project_id,
        stack_tags=stack_tags,
        duration_ms=(time.perf_counter() - start_t) * 1000.0,
        compiled_files_count=len(sync_files) if sync_files is not None else 0,
        executed_scripts=script_res.executed_slugs,
        state_updates=script_res.state_updates,
        system_message=sys_msg,
    )
    await _log_hook_event(
        db,
        hook_in,
        response_dict,
        telemetry=telemetry,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return response_dict


@hooks_router.post("/api/hooks/pre-tool-use", tags=["hooks"])
async def hook_pre_tool_use(
    raw_payload: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """Перехватывает вызов инструмента: проверяет `DecisionEngine`, серверные guardrails, скрипты и метрики."""
    start_t = time.perf_counter()
    hook_in = normalize_hook_payload(HookEventType.PRE_TOOL_USE, raw_payload)
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    engine = _get_engine(request)
    dispatcher = _get_script_dispatcher(request)

    tenant_id = _resolve_auth_tenant_id(request)
    project_id = resolve_project_id_from_hook(request, raw_payload, hook_in.workspace_path)
    scoped_conv_id = _scope_conversation_id(tenant_id, hook_in.conversation_id)
    stack_tags, profile_overrides = await _resolve_project_context(
        db,
        hook_in.workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    target_path = str(
        hook_in.tool_args.get("Path")
        or hook_in.tool_args.get("path")
        or hook_in.tool_args.get("file_path")
        or ""
    )
    is_plan_write = hook_in.tool_name in ("write_file", "edit_file") and (
        target_path.endswith("implementation_plan.md")
    )

    if is_plan_write:
        raw_edits = hook_in.tool_args.get("Edits") or hook_in.tool_args.get("edits")
        edits_text = (
            "\n".join(str(item.get("Replacement") or item.get("replacement") or "") for item in raw_edits if isinstance(item, dict))
            if isinstance(raw_edits, list)
            else ""
        )
        plan_content = str(
            hook_in.tool_args.get("Content")
            or hook_in.tool_args.get("Replacement")
            or hook_in.tool_args.get("content")
            or edits_text
            or ""
        )
        dec_req = DecisionRequest(
            domain=DecisionDomain.PLAN_VALIDATION,
            conversation_id=scoped_conv_id,
            workspace_path=hook_in.workspace_path,
            agent_type=hook_in.agent_type,
            stack_tags=list(stack_tags),
            payload={
                "content": plan_content,
                "path": target_path,
                "tenant_id": tenant_id,
                "project_id": project_id,
            },
        )
    else:
        dec_req = DecisionRequest(
            domain=DecisionDomain.TOOL_SAFETY,
            conversation_id=scoped_conv_id,
            workspace_path=hook_in.workspace_path,
            agent_type=hook_in.agent_type,
            stack_tags=list(stack_tags),
            payload={
                "tool_name": hook_in.tool_name,
                "tool_args": hook_in.tool_args,
                "profile_overrides": profile_overrides,
                "tenant_id": tenant_id,
                "project_id": project_id,
            },
        )

    resolution = await engine.evaluate(dec_req)
    guardrail_res = await evaluate_cloud_guardrails(
        db,
        hook_in,
        profile_overrides=profile_overrides,
        tenant_id=tenant_id,
    )
    script_res = await dispatcher.execute_hook_scripts(
        hook_in,
        stack_tags,
        profile_overrides,
        tenant_id=tenant_id,
        scoped_conversation_id=scoped_conv_id,
    )
    resolution = _merge_pre_tool_verdict(
        resolution,
        action=guardrail_res.action,
        reason=guardrail_res.reason,
        overwrite_args=guardrail_res.overwrite_args,
        tier_label="cloud_server_guardrail",
    )
    resolution = _merge_pre_tool_verdict(
        resolution,
        action=script_res.action,
        reason=script_res.reason,
        overwrite_args=script_res.overwrite_args,
        tier_label="hook_script_dispatcher",
    )

    session_call_count = 1
    if redis_store is not None and redis_store.is_connected and hasattr(redis_store, "record_tool_frequency"):
        try:
            session_call_count = await redis_store.record_tool_frequency(
                scoped_conv_id,
                hook_in.tool_name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Tool frequency tracking failed: %s", exc)

    tool_metrics: dict[str, Any] = {
        **classify_tool_invocation(
            hook_in.tool_name,
            hook_in.tool_args,
            verdict=resolution.action.value,
            is_plan_write=is_plan_write,
        ),
        "session_call_count": session_call_count,
        "guardrail_hits": list(guardrail_res.matched_slugs),
        "tenant_id": tenant_id,
        "project_id": project_id,
    }

    response_dict = format_hook_response(
        HookEventType.PRE_TOOL_USE,
        hook_in.dialect,
        resolution,
    )
    telemetry = build_and_log_hook_telemetry(
        event_type=HookEventType.PRE_TOOL_USE.value,
        agent_type=hook_in.agent_type.value,
        workspace_path=hook_in.workspace_path or project_id,
        stack_tags=stack_tags,
        duration_ms=(time.perf_counter() - start_t) * 1000.0,
        verdict=resolution.action.value,
        decided_by_tier=resolution.decided_by_tier,
        reason=resolution.reason,
        tool_name=hook_in.tool_name,
        tool_args=hook_in.tool_args,
        executed_scripts=script_res.executed_slugs,
        state_updates=script_res.state_updates,
        transcript_path=hook_in.transcript_path,
        raw_payload=raw_payload,
        tool_metrics=tool_metrics,
    )
    await _log_hook_event(
        db,
        hook_in,
        response_dict,
        telemetry=telemetry,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return response_dict


@hooks_router.post("/api/hooks/post-tool-use", tags=["hooks"])
async def hook_post_tool_use(
    raw_payload: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """Фиксирует ошибку инструмента в Redis и исполняет скрипты `post-tool-use` (трекинг файлов и др.)."""
    start_t = time.perf_counter()
    hook_in = normalize_hook_payload(HookEventType.POST_TOOL_USE, raw_payload)
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    dispatcher = _get_script_dispatcher(request)

    tenant_id = _resolve_auth_tenant_id(request)
    project_id = resolve_project_id_from_hook(request, raw_payload, hook_in.workspace_path)
    scoped_conv_id = _scope_conversation_id(tenant_id, hook_in.conversation_id)
    stack_tags, profile_overrides = await _resolve_project_context(
        db,
        hook_in.workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    cmd = ""
    for key in COMMAND_ARG_KEYS:
        val = hook_in.tool_args.get(key)
        if isinstance(val, str) and val.strip():
            cmd = val.strip()
            break

    eph_parts: list[str] = []
    if redis_store is not None and redis_store.is_connected:
        try:
            if hook_in.error:
                fail_count = await redis_store.record_tool_failure(
                    scoped_conv_id,
                    SessionLastError(
                        tool_name=hook_in.tool_name,
                        command=cmd or hook_in.tool_name,
                        error_text=hook_in.error,
                        step_idx=hook_in.step_idx,
                    ),
                )
                eph_parts.append(
                    POST_TOOL_USE_FAILURE_TEMPLATE.format(
                        fail_count=fail_count,
                        tool_name=hook_in.tool_name,
                    )
                )
            else:
                candidate = await redis_store.mark_error_resolved(
                    scoped_conv_id,
                    recovery_command=cmd or hook_in.tool_name,
                )
                if candidate is not None:
                    eph_parts.append(POST_TOOL_USE_RECOVERY_MESSAGE)
        except Exception as exc:  # noqa: BLE001
            logger.debug("PostToolUse Redis tracking failed: %s", exc)

    script_res = await dispatcher.execute_hook_scripts(
        hook_in,
        stack_tags,
        profile_overrides,
        tenant_id=tenant_id,
        scoped_conversation_id=scoped_conv_id,
    )
    eph_parts.extend(script_res.ephemeral_messages)
    eph_msg = "\n\n".join(eph_parts) if eph_parts else None

    response_dict = format_hook_response(
        HookEventType.POST_TOOL_USE,
        hook_in.dialect,
        ephemeral_message=eph_msg,
    )
    telemetry = build_and_log_hook_telemetry(
        event_type=HookEventType.POST_TOOL_USE.value,
        agent_type=hook_in.agent_type.value,
        workspace_path=hook_in.workspace_path or project_id,
        stack_tags=stack_tags,
        duration_ms=(time.perf_counter() - start_t) * 1000.0,
        verdict="error" if hook_in.error else "ok",
        decided_by_tier="redis_working_memory",
        reason=hook_in.error,
        tool_name=hook_in.tool_name,
        tool_args=hook_in.tool_args,
        ephemeral_message=eph_msg,
        executed_scripts=script_res.executed_slugs,
        state_updates=script_res.state_updates,
        transcript_path=hook_in.transcript_path,
        raw_payload=raw_payload,
    )
    await _log_hook_event(
        db,
        hook_in,
        response_dict,
        telemetry=telemetry,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return response_dict


@hooks_router.post("/api/hooks/pre-invocation", tags=["hooks"])
async def hook_pre_invocation(
    raw_payload: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """Анализирует контекст перед вызовом LLM: ре-гидратация и архивация `/compact` (`SPEC-003`), `/plan` и RAG."""
    start_t = time.perf_counter()
    hook_in = normalize_hook_payload(HookEventType.PRE_INVOCATION, raw_payload)
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    engine = _get_engine(request)
    dispatcher = _get_script_dispatcher(request)
    compaction_store = _get_compaction_store(request)

    tenant_id = _resolve_auth_tenant_id(request)
    project_id = resolve_project_id_from_hook(request, raw_payload, hook_in.workspace_path)
    scoped_conv_id = _scope_conversation_id(tenant_id, hook_in.conversation_id)
    stack_tags, profile_overrides = await _resolve_project_context(
        db,
        hook_in.workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    inspection = inspect_transcript_tail_detailed(
        hook_in.transcript_path,
        fallback_step_idx=hook_in.step_idx,
        raw_payload=raw_payload,
    )
    active_prompt = hook_in.prompt or inspection.last_user_prompt
    hints: list[str] = []
    sys_parts: list[str] = []
    rag_source = ""
    matched_rules: list[tuple[str, float]] = []
    matched_skills: list[tuple[str, float, bool]] = []
    is_plan_mode = False

    if inspection.is_post_compact:
        checkpoint = inspection.checkpoint
        already_processed = False
        if (
            checkpoint is not None
            and redis_store is not None
            and redis_store.is_connected
        ):
            try:
                last_hash, _ = await redis_store.get_last_compaction_checkpoint(
                    scoped_conv_id
                )
                if last_hash and last_hash == checkpoint.checkpoint_hash:
                    already_processed = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("Compaction checkpoint Redis lookup failed: %s", exc)

        if not already_processed:
            try:
                rehydrated_msg = PRE_INVOCATION_POST_COMPACT_MESSAGE.format(
                    project_id=project_id or DEFAULT_TENANT_ID
                )
            except (KeyError, ValueError):
                rehydrated_msg = PRE_INVOCATION_POST_COMPACT_MESSAGE
            idx_text = str(raw_payload.get("context_index_md") or "").strip()
            if not idx_text:
                idx_text = await _load_cloud_context_index_md(
                    db,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    workspace_path=hook_in.workspace_path,
                )
            if idx_text:
                active_ctx_block = PRE_INVOCATION_ACTIVE_CONTEXT_TEMPLATE.format(index_md=idx_text)
                rehydrated_msg = f"{rehydrated_msg}\n\n{active_ctx_block}"
            sys_parts.append(rehydrated_msg)

            if checkpoint is not None:
                if checkpoint.summary_text.strip():
                    try:
                        await compaction_store.archive_compaction(
                            conversation_id=hook_in.conversation_id,
                            workspace_path=hook_in.workspace_path,
                            agent_type=hook_in.agent_type,
                            step_idx=checkpoint.step_idx,
                            checkpoint_hash=checkpoint.checkpoint_hash,
                            summary_text=checkpoint.summary_text,
                            stack_tags=stack_tags,
                            tenant_id=tenant_id,
                            project_id=project_id,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Post-compaction archival failed: %s", exc)

                if redis_store is not None and redis_store.is_connected:
                    try:
                        await redis_store.record_compaction_checkpoint(
                            scoped_conv_id,
                            checkpoint.checkpoint_hash,
                            checkpoint.step_idx,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Compaction checkpoint Redis record failed: %s", exc)

    if active_prompt.strip():
        prompt_hash = compute_checkpoint_hash(active_prompt)
        prompt_already_enriched = False
        already_injected_slugs: set[str] = set()
        if redis_store is not None and redis_store.is_connected:
            try:
                meta = await redis_store.get_session_meta(scoped_conv_id)
                raw_injected = str(
                    meta.get(SessionMetaField.INJECTED_RAG_SLUGS.value) or ""
                ).strip()
                if raw_injected:
                    already_injected_slugs = {
                        s.strip().lower() for s in raw_injected.split(",") if s.strip()
                    }
                if meta.get(SessionMetaField.LAST_PRE_INVOCATION_HASH.value) == prompt_hash:
                    prompt_already_enriched = True
                else:
                    await redis_store.set_session_meta_field(
                        scoped_conv_id,
                        SessionMetaField.LAST_PRE_INVOCATION_HASH,
                        prompt_hash,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("PreInvocation prompt hash check failed: %s", exc)

        active_settings: CoreSettings = getattr(request.app.state, "settings", get_settings())
        embedding_client: EmbeddingClient = getattr(
            request.app.state,
            "embedding_client",
            None,
        ) or EmbeddingClient(active_settings)
        compiler: HarnessCompiler = getattr(request.app.state, "compiler", None) or HarnessCompiler(
            db=db,
            redis=redis_store,
            embedding_client=embedding_client,
            mcp_url=_build_local_mcp_url(active_settings),
            plugin_version=active_settings.version,
        )
        if db is not None and compiler._db is not db:
            compiler._db = db
        if redis_store is not None and compiler._redis is not redis_store:
            compiler._redis = redis_store

        prompt_lower = active_prompt.lower()
        is_plan_mode = not prompt_already_enriched and any(
            kw in prompt_lower for kw in PLAN_KEYWORDS
        )
        if is_plan_mode:
            hints.append(
                await _build_plan_best_practices_hint(
                    compiler=compiler,
                    engine=engine,
                    active_prompt=active_prompt,
                    stack_tags=stack_tags,
                    profile_overrides=profile_overrides,
                    compaction_store=compaction_store,
                    workspace_path=hook_in.workspace_path,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
            )

        if not prompt_already_enriched:
            try:
                rag_result = await compiler.select_dynamic_components_for_prompt(
                    active_prompt,
                    stack_tags,
                    profile_overrides=profile_overrides,
                    embedding_client=embedding_client,
                )
                new_rules = tuple(
                    r for r in rag_result.rules if r.slug.strip().lower() not in already_injected_slugs
                )
                new_skills = tuple(
                    s for s in rag_result.skills if s.slug.strip().lower() not in already_injected_slugs
                )
                filtered_rag = DynamicPromptRAGResult(
                    rules=new_rules,
                    skills=new_skills,
                    source=rag_result.source,
                )
                rag_source = str(
                    getattr(filtered_rag, "source", "")
                    or (
                        "pgvector+tsvector"
                        if getattr(embedding_client, "is_configured", False)
                        else "tsvector+trgm"
                    )
                )
                matched_rules = [(r.slug, r.relevance) for r in filtered_rag.rules]
                matched_skills = [
                    (s.slug, s.relevance, s.is_full_blueprint) for s in filtered_rag.skills
                ]
                dynamic_hint = filtered_rag.format_ephemeral_hint()
                if dynamic_hint:
                    hints.append(dynamic_hint)
                    newly_injected_slugs = [r.slug for r in new_rules] + [s.slug for s in new_skills]
                    await increment_components_usage(db, newly_injected_slugs)
                    if redis_store is not None and redis_store.is_connected:
                        updated_slugs = sorted(
                            already_injected_slugs
                            | {r.slug.strip().lower() for r in new_rules}
                            | {s.slug.strip().lower() for s in new_skills}
                        )
                        try:
                            await redis_store.set_session_meta_field(
                                scoped_conv_id,
                                SessionMetaField.INJECTED_RAG_SLUGS,
                                ",".join(updated_slugs),
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("PreInvocation injected slugs update failed: %s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("PreInvocation dynamic prompt RAG failed: %s", exc)

    if redis_store is not None and redis_store.is_connected:
        try:
            last_err = await redis_store.get_last_error(scoped_conv_id)
            if last_err is not None:
                matches = await engine.search_memories(
                    last_err.error_text,
                    stack_tags,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                if matches:
                    top = matches[0]
                    hints.append(
                        ERROR_RECOVERY_RAG_TEMPLATE.format(
                            title=top["title"],
                            solution=top["solution"],
                        )
                    )
                else:
                    hints.append(
                        ACTIVE_SESSION_ERROR_TEMPLATE.format(
                            tool_name=last_err.tool_name,
                            error_text=last_err.error_text[:200],
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug("PreInvocation error lookup failed: %s", exc)

    script_res = await dispatcher.execute_hook_scripts(
        hook_in,
        stack_tags,
        profile_overrides,
        tenant_id=tenant_id,
        scoped_conversation_id=scoped_conv_id,
    )
    sys_parts.extend(script_res.system_messages)
    hints.extend(script_res.ephemeral_messages)

    sys_msg = "\n\n".join(sys_parts) if sys_parts else None
    eph_msg = "\n\n".join(hints) if hints else None
    response_dict = format_hook_response(
        HookEventType.PRE_INVOCATION,
        hook_in.dialect,
        system_message=sys_msg,
        ephemeral_message=eph_msg,
    )
    telemetry = build_and_log_hook_telemetry(
        event_type=HookEventType.PRE_INVOCATION.value,
        agent_type=hook_in.agent_type.value,
        workspace_path=hook_in.workspace_path or project_id,
        stack_tags=stack_tags,
        duration_ms=(time.perf_counter() - start_t) * 1000.0,
        rag_source=rag_source,
        matched_rules=matched_rules,
        matched_skills=matched_skills,
        is_plan_mode=is_plan_mode,
        is_post_compact=inspection.is_post_compact,
        prompt=active_prompt,
        system_message=sys_msg,
        ephemeral_message=eph_msg,
        executed_scripts=script_res.executed_slugs,
        state_updates=script_res.state_updates,
        transcript_path=hook_in.transcript_path,
        raw_payload=raw_payload,
    )
    await _log_hook_event(
        db,
        hook_in,
        response_dict,
        telemetry=telemetry,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return response_dict


@hooks_router.post("/api/hooks/stop", tags=["hooks"])
async def hook_stop(
    raw_payload: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    """Перехватывает завершение хода: исполняет скрипты `stop` (`enforce-context-sync` и др.) и рефлексию `Harness`."""
    start_t = time.perf_counter()
    hook_in = normalize_hook_payload(HookEventType.STOP, raw_payload)
    db: PostgresDatabase | None = getattr(request.app.state, "db", None)
    redis_store: RedisSessionStore | None = getattr(request.app.state, "redis", None)
    dispatcher = _get_script_dispatcher(request)

    tenant_id = _resolve_auth_tenant_id(request)
    project_id = resolve_project_id_from_hook(request, raw_payload, hook_in.workspace_path)
    scoped_conv_id = _scope_conversation_id(tenant_id, hook_in.conversation_id)
    stack_tags, profile_overrides = await _resolve_project_context(
        db,
        hook_in.workspace_path,
        raw_payload,
        tenant_id=tenant_id,
        project_id=project_id,
    )

    resolution = DecisionResolution(
        domain=DecisionDomain.HARNESS_PROBE,
        action=VerdictAction.ALLOW,
        decided_by_tier="stop_gate",
    )

    script_res = await dispatcher.execute_hook_scripts(
        hook_in,
        stack_tags,
        profile_overrides,
        tenant_id=tenant_id,
        scoped_conversation_id=scoped_conv_id,
    )
    if script_res.action != VerdictAction.ALLOW:
        resolution = DecisionResolution(
            domain=DecisionDomain.HARNESS_PROBE,
            action=script_res.action,
            decided_by_tier="hook_script_dispatcher",
            reason=script_res.reason,
        )
    elif not hook_in.stop_hook_active and redis_store is not None and redis_store.is_connected:
        try:
            meta = await redis_store.get_session_meta(scoped_conv_id)
            resolved_flag = meta.get(SessionMetaField.RESOLVED_ERROR.value) == RedisFlag.TRUE.value
            prompted_flag = meta.get(SessionMetaField.REFLECTION_PROMPTED.value) == RedisFlag.TRUE.value
            if resolved_flag and not prompted_flag:
                await redis_store.mark_reflection_prompted(scoped_conv_id)
                resolution = DecisionResolution(
                    domain=DecisionDomain.HARNESS_PROBE,
                    action=VerdictAction.CONTINUE,
                    decided_by_tier="stop_reflection_gate",
                    reason=STOP_REFLECTION_REASON_MESSAGE,
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Stop hook Redis check failed: %s", exc)

    response_dict = format_hook_response(
        HookEventType.STOP,
        hook_in.dialect,
        resolution,
    )
    telemetry = build_and_log_hook_telemetry(
        event_type=HookEventType.STOP.value,
        agent_type=hook_in.agent_type.value,
        workspace_path=hook_in.workspace_path or project_id,
        stack_tags=stack_tags,
        duration_ms=(time.perf_counter() - start_t) * 1000.0,
        verdict=resolution.action.value,
        decided_by_tier=resolution.decided_by_tier,
        reason=resolution.reason,
        executed_scripts=script_res.executed_slugs,
        state_updates=script_res.state_updates,
        transcript_path=hook_in.transcript_path,
        raw_payload=raw_payload,
    )
    await _log_hook_event(
        db,
        hook_in,
        response_dict,
        telemetry=telemetry,
        tenant_id=tenant_id,
        project_id=project_id,
    )
    return response_dict


__all__ = [
    "_build_plan_best_practices_hint",
    "hook_post_tool_use",
    "hook_pre_invocation",
    "hook_pre_tool_use",
    "hook_session_start",
    "hook_stop",
    "hooks_router",
]
