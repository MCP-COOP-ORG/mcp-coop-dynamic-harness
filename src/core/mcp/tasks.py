"""Асинхронное расширение MCP Tasks (`io.modelcontextprotocol/tasks`, Layer 2).

Реализует:
- `TaskManager`: управление долгоживущими задачами MCP поверх таблицы PostgreSQL `mcp_tasks`,
  оперативного кэша Redis (`mcp:task:{tenant_id}:{task_id}`) и фоновых `asyncio.Task` с отменой
  и строгой изоляцией по `tenant_id`.
- `TasksExtension(Extension)`: подключение методов `tasks/get`, `tasks/cancel`, `tasks/list`,
  `tasks/result` через нативный интерфейс `MethodBinding` (`mcp>=2.3.0`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CancelTaskRequestParams,
    CancelTaskResult,
    GetTaskPayloadRequestParams,
    GetTaskRequestParams,
    GetTaskResult,
    ListTasksResult,
    PaginatedRequestParams,
    Task,
)

from src.core.auth import get_current_auth_context
from src.core.config import DEFAULT_TENANT_ID
from src.core.db.redis_client import REDIS_KEY_SEPARATOR
from src.core.enums import MCPTaskStatus

if TYPE_CHECKING:
    from fastapi import FastAPI

    from src.core.db.postgres import PostgresDatabase
    from src.core.db.redis_client import RedisSessionStore

logger = logging.getLogger("mcp_coop.core.mcp.tasks")

TASKS_EXTENSION_ID: str = "io.modelcontextprotocol/tasks"
DEFAULT_TASK_TTL_MS: int = 300_000
DEFAULT_TASK_POLL_INTERVAL_MS: int = 1_000
DEFAULT_TASK_LIST_LIMIT: int = 20
MAX_TASK_LIST_LIMIT: int = 100
MAX_FALLBACK_TASKS: int = 500
MAX_TASK_ERROR_MESSAGE_CHARS: int = 160
REDIS_MCP_TASK_PREFIX: str = "mcp:task"

TASK_PROGRESS_QUEUED: float = 0.0
TASK_PROGRESS_RUNNING: float = 0.15
TASK_PROGRESS_COMPLETED: float = 1.0

WireTaskStatus = Literal["working", "input_required", "completed", "failed", "cancelled"]

MCP_TASK_STATUS_MAP: dict[MCPTaskStatus, WireTaskStatus] = {
    MCPTaskStatus.PENDING: "working",
    MCPTaskStatus.RUNNING: "working",
    MCPTaskStatus.COMPLETED: "completed",
    MCPTaskStatus.FAILED: "failed",
    MCPTaskStatus.CANCELLED: "cancelled",
}

TERMINAL_TASK_STATUSES: frozenset[MCPTaskStatus] = frozenset(
    {
        MCPTaskStatus.COMPLETED,
        MCPTaskStatus.FAILED,
        MCPTaskStatus.CANCELLED,
    }
)

INSERT_MCP_TASK_SQL: str = """
INSERT INTO mcp_tasks (
    task_id,
    tenant_id,
    tool_name,
    status,
    status_message,
    progress,
    result_json,
    error_text,
    ttl_ms,
    created_at,
    updated_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10::timestamptz, $10::timestamptz)
"""

UPDATE_MCP_TASK_STATUS_SQL: str = """
UPDATE mcp_tasks
SET
    status = $3,
    status_message = $4,
    progress = $5,
    result_json = COALESCE($6::jsonb, result_json),
    error_text = $7,
    updated_at = $8::timestamptz
WHERE task_id = $1
  AND tenant_id = $2
  AND ($9::boolean = FALSE OR status <> 'cancelled')
"""

SELECT_MCP_TASK_BY_ID_SQL: str = """
SELECT
    task_id,
    tenant_id,
    tool_name,
    status,
    status_message,
    progress,
    result_json,
    error_text,
    ttl_ms,
    created_at,
    updated_at
FROM mcp_tasks
WHERE task_id = $1
  AND tenant_id = $2
LIMIT 1
"""

LIST_MCP_TASKS_SQL: str = """
SELECT
    task_id,
    tenant_id,
    tool_name,
    status,
    status_message,
    progress,
    result_json,
    error_text,
    ttl_ms,
    created_at,
    updated_at
FROM mcp_tasks
WHERE tenant_id = $1
ORDER BY created_at DESC
LIMIT $2
OFFSET $3
"""


def _now_iso() -> str:
    """Возвращает текущую временную метку UTC в формате ISO-8601."""
    return datetime.now(UTC).isoformat()


def _to_iso_timestamp(value: Any, fallback: str) -> str:
    """Нормализует `datetime` или строковую дату в ISO-8601 строку."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC).isoformat()
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


def _to_wire_status(raw_status: str) -> WireTaskStatus:
    """Маппит внутренний статус `MCPTaskStatus` на спецификацию MCP Tasks."""
    try:
        enum_val = MCPTaskStatus(raw_status)
    except ValueError:
        return "working"
    return MCP_TASK_STATUS_MAP.get(enum_val, "working")


def _parse_result_json(raw_result: Any) -> dict[str, Any] | None:
    """Безопасно нормализует сохранённый JSON-результат задачи из БД или Redis."""
    if raw_result is None:
        return None
    if isinstance(raw_result, Mapping):
        return dict(raw_result)
    if isinstance(raw_result, str) and raw_result.strip():
        try:
            loaded = json.loads(raw_result)
            if isinstance(loaded, Mapping):
                return dict(loaded)
        except ValueError:
            return None
    return None


def _parse_cursor_offset(cursor: str | None) -> int:
    """Безопасно извлекает целочисленное смещение пагинации из `cursor`."""
    if cursor is None or not cursor.strip():
        return 0
    try:
        return max(0, int(cursor.strip()))
    except ValueError as exc:
        raise MCPError(INVALID_PARAMS, f"Invalid pagination cursor '{cursor}'") from exc


class TaskManager:
    """Оркестратор фоновых MCP-задач с хранением в PostgreSQL, кэшем Redis и тенантной изоляцией.

    Почему используется трёхуровневое хранение (PostgreSQL + Redis + fallback-словарь):
    - PostgreSQL (`mcp_tasks`) обеспечивает долговечность и аудит между перезапусками и репликами.
    - Redis (`mcp:task:{tenant_id}:{task_id}`) ускоряет частый поллинг `tasks/get` без нагрузки на БД.
    - Ограниченный fallback-словарь позволяет выполнять unit-тесты и degraded-режим при отключённых БД и Redis.
    """

    def __init__(self, app: FastAPI) -> None:
        self._app: FastAPI = app
        self._running_handles: dict[str, asyncio.Task[Any]] = {}
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._fallback_tasks: dict[tuple[str, str], dict[str, Any]] = {}

    def _get_task_lock(self, task_id: str) -> asyncio.Lock:
        """Возвращает или создаёт локальный `asyncio.Lock` для атомарных переходов статуса задачи."""
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    def _store_fallback_record(self, tenant_id: str, task_id: str, record: dict[str, Any]) -> None:
        """Сохраняет запись во fallback-словарь с ограничением размера `MAX_FALLBACK_TASKS`."""
        key = (tenant_id, task_id)
        if key not in self._fallback_tasks and len(self._fallback_tasks) >= MAX_FALLBACK_TASKS:
            oldest_key = next(iter(self._fallback_tasks))
            self._fallback_tasks.pop(oldest_key, None)
        self._fallback_tasks[key] = dict(record)

    @property
    def _db(self) -> PostgresDatabase | None:
        """Возвращает активный пул PostgreSQL из `app.state.db`."""
        return getattr(self._app.state, "db", None)

    @property
    def _redis(self) -> RedisSessionStore | None:
        """Возвращает активное хранилище Redis из `app.state.redis`."""
        return getattr(self._app.state, "redis", None)

    @staticmethod
    def _redis_key(tenant_id: str, task_id: str) -> str:
        """Формирует изолированный по тенанту ключ Redis `mcp:task:{tenant_id}:{task_id}`."""
        return REDIS_KEY_SEPARATOR.join((REDIS_MCP_TASK_PREFIX, tenant_id, task_id))

    @staticmethod
    def _normalize_record(raw: Mapping[str, Any]) -> dict[str, Any]:
        """Приводит запись задачи из БД/Redis/fallback к единому каноническому виду."""
        fallback_now = _now_iso()
        return {
            "task_id": str(raw["task_id"]),
            "tenant_id": str(raw.get("tenant_id") or DEFAULT_TENANT_ID),
            "tool_name": str(raw.get("tool_name") or ""),
            "status": str(raw.get("status") or MCPTaskStatus.PENDING.value),
            "status_message": str(raw.get("status_message") or ""),
            "progress": float(raw.get("progress") or 0.0),
            "result_json": _parse_result_json(raw.get("result_json")),
            "error_text": str(raw.get("error_text") or ""),
            "ttl_ms": int(raw.get("ttl_ms") or DEFAULT_TASK_TTL_MS),
            "created_at": _to_iso_timestamp(raw.get("created_at"), fallback_now),
            "updated_at": _to_iso_timestamp(raw.get("updated_at"), fallback_now),
        }

    async def _cache_in_redis(self, record: dict[str, Any]) -> None:
        """Сохраняет сериализованное состояние задачи в Redis с TTL."""
        redis_store = self._redis
        if redis_store is None or not redis_store.is_connected:
            return
        ttl_seconds = max(1, int(record.get("ttl_ms") or DEFAULT_TASK_TTL_MS) // 1_000)
        key = self._redis_key(record["tenant_id"], record["task_id"])
        try:
            await redis_store.client.set(
                key,
                json.dumps(record, ensure_ascii=False),
                ex=ttl_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to cache MCP task '%s' in Redis: %s", record["task_id"], exc)

    async def _persist_initial_record(self, record: dict[str, Any]) -> None:
        """Записывает созданную задачу в PostgreSQL, Redis и (при отсутствии БД) во fallback."""
        db = self._db
        if db is not None and db.is_connected:
            created_dt = datetime.fromisoformat(record["created_at"])
            result_str = (
                json.dumps(record["result_json"], ensure_ascii=False)
                if record["result_json"] is not None
                else None
            )
            await db.pool.execute(
                INSERT_MCP_TASK_SQL,
                record["task_id"],
                record["tenant_id"],
                record["tool_name"],
                record["status"],
                record["status_message"],
                record["progress"],
                result_str,
                record["error_text"],
                record["ttl_ms"],
                created_dt,
            )
        else:
            self._store_fallback_record(record["tenant_id"], record["task_id"], record)

        await self._cache_in_redis(record)

    async def _update_task_record(
        self,
        *,
        task_id: str,
        tenant_id: str,
        status: MCPTaskStatus,
        status_message: str,
        progress: float | None = None,
        result_json: dict[str, Any] | None = None,
        error_text: str = "",
        preserve_cancelled: bool = True,
    ) -> dict[str, Any] | None:
        """Обновляет статус задачи в PostgreSQL, Redis и fallback-словаре с защитой от гонок отмены."""
        async with self._get_task_lock(task_id):
            existing = await self._load_task_record(task_id, tenant_id=tenant_id)
            if existing is None:
                return None

            if (
                preserve_cancelled
                and existing["status"] == MCPTaskStatus.CANCELLED.value
                and status != MCPTaskStatus.CANCELLED
            ):
                return existing

            effective_progress = (
                float(existing["progress"]) if progress is None else float(progress)
            )
            now_iso = _now_iso()
            updated = {
                **existing,
                "status": status.value,
                "status_message": status_message,
                "progress": effective_progress,
                "result_json": result_json if result_json is not None else existing.get("result_json"),
                "error_text": error_text,
                "updated_at": now_iso,
            }

            db = self._db
            if db is not None and db.is_connected:
                updated_dt = datetime.fromisoformat(now_iso)
                result_str = (
                    json.dumps(result_json, ensure_ascii=False)
                    if result_json is not None
                    else None
                )
                exec_status = await db.pool.execute(
                    UPDATE_MCP_TASK_STATUS_SQL,
                    task_id,
                    tenant_id,
                    status.value,
                    status_message,
                    effective_progress,
                    result_str,
                    error_text,
                    updated_dt,
                    preserve_cancelled,
                )
                if preserve_cancelled and exec_status == "UPDATE 0":
                    refreshed = await db.pool.fetchrow(SELECT_MCP_TASK_BY_ID_SQL, task_id, tenant_id)
                    if refreshed is not None:
                        normalized = self._normalize_record(refreshed)
                        await self._cache_in_redis(normalized)
                        return normalized
                    return existing
            else:
                self._store_fallback_record(tenant_id, task_id, updated)

            await self._cache_in_redis(updated)
            return updated

    async def _load_task_record(
        self,
        task_id: str,
        *,
        tenant_id: str,
    ) -> dict[str, Any] | None:
        """Читает задачу сначала из Redis, затем из PostgreSQL или fallback со строгим фильтром `tenant_id`."""
        redis_store = self._redis
        if redis_store is not None and redis_store.is_connected:
            try:
                raw_cached = await redis_store.client.get(self._redis_key(tenant_id, task_id))
                if raw_cached:
                    loaded = json.loads(raw_cached)
                    if isinstance(loaded, Mapping) and str(loaded.get("tenant_id")) == tenant_id:
                        return self._normalize_record(loaded)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis read failed for MCP task '%s': %s", task_id, exc)

        db = self._db
        if db is not None and db.is_connected:
            row = await db.pool.fetchrow(SELECT_MCP_TASK_BY_ID_SQL, task_id, tenant_id)
            if row is not None:
                return self._normalize_record(row)
            return None

        fallback_row = self._fallback_tasks.get((tenant_id, task_id))
        if fallback_row is not None:
            return self._normalize_record(fallback_row)
        return None

    async def _require_task_record(self, task_id: str, *, tenant_id: str) -> dict[str, Any]:
        """Возвращает запись задачи для указанного тенанта либо поднимает `MCPError(INVALID_PARAMS)`."""
        clean_task_id = task_id.strip()
        if not clean_task_id:
            raise MCPError(INVALID_PARAMS, "Task 'taskId' is required")
        record = await self._load_task_record(clean_task_id, tenant_id=tenant_id)
        if record is None:
            raise MCPError(INVALID_PARAMS, f"Task '{clean_task_id}' not found")
        return record

    async def create_and_start(
        self,
        *,
        tenant_id: str,
        tool_name: str,
        coro_factory: Callable[[], Awaitable[dict[str, Any]]],
        ttl_ms: int = DEFAULT_TASK_TTL_MS,
    ) -> dict[str, Any]:
        """Создаёт запись MCP-задачи, запускает её в фоне и мгновенно возвращает handle."""
        task_id = f"task_{uuid.uuid4().hex[:16]}"
        now_iso = _now_iso()
        initial_record: dict[str, Any] = {
            "task_id": task_id,
            "tenant_id": tenant_id,
            "tool_name": tool_name,
            "status": MCPTaskStatus.PENDING.value,
            "status_message": "Task queued",
            "progress": TASK_PROGRESS_QUEUED,
            "result_json": None,
            "error_text": "",
            "ttl_ms": ttl_ms,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        await self._persist_initial_record(initial_record)

        async def _runner() -> None:
            try:
                await self._update_task_record(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    status=MCPTaskStatus.RUNNING,
                    status_message="Task running",
                    progress=TASK_PROGRESS_RUNNING,
                )
                result = await coro_factory()
                await self._update_task_record(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    status=MCPTaskStatus.COMPLETED,
                    status_message="Task completed",
                    progress=TASK_PROGRESS_COMPLETED,
                    result_json=result,
                )
            except asyncio.CancelledError:
                try:
                    current = await self._load_task_record(task_id, tenant_id=tenant_id)
                    if current is None or current["status"] != MCPTaskStatus.CANCELLED.value:
                        await self._update_task_record(
                            task_id=task_id,
                            tenant_id=tenant_id,
                            status=MCPTaskStatus.CANCELLED,
                            status_message="Cancelled by request",
                            progress=None,
                            preserve_cancelled=False,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Failed to persist cancellation for task '%s': %s", task_id, exc)
                raise
            except Exception as exc:
                logger.exception("Background MCP task '%s' failed", task_id)
                await self._update_task_record(
                    task_id=task_id,
                    tenant_id=tenant_id,
                    status=MCPTaskStatus.FAILED,
                    status_message=f"Failed: {str(exc)[:MAX_TASK_ERROR_MESSAGE_CHARS]}",
                    progress=TASK_PROGRESS_COMPLETED,
                    error_text=str(exc),
                )
            finally:
                self._running_handles.pop(task_id, None)
                self._task_locks.pop(task_id, None)

        bg_task = asyncio.create_task(_runner(), name=f"mcp-task-{task_id}")
        self._running_handles[task_id] = bg_task

        return {
            "task": {
                "taskId": task_id,
                "status": "working",
                "statusMessage": "Task queued",
                "createdAt": now_iso,
                "lastUpdatedAt": now_iso,
                "ttl": ttl_ms,
                "pollInterval": DEFAULT_TASK_POLL_INTERVAL_MS,
            },
            "taskId": task_id,
            "status": "working",
            "mode": "async_task",
        }

    async def get_task(self, task_id: str, *, tenant_id: str) -> GetTaskResult:
        """Возвращает текущее состояние задачи `GetTaskResult` для владельца `tenant_id`."""
        record = await self._require_task_record(task_id, tenant_id=tenant_id)
        return GetTaskResult(
            task_id=record["task_id"],
            status=_to_wire_status(record["status"]),
            status_message=record["status_message"] or None,
            created_at=record["created_at"],
            last_updated_at=record["updated_at"],
            ttl=record["ttl_ms"],
            poll_interval=DEFAULT_TASK_POLL_INTERVAL_MS,
        )

    async def cancel_task(self, task_id: str, *, tenant_id: str) -> CancelTaskResult:
        """Отменяет выполняющуюся задачу `task_id` тенанта и прерывает фоновый `asyncio.Task`."""
        record = await self._require_task_record(task_id, tenant_id=tenant_id)
        try:
            current_status = MCPTaskStatus(record["status"])
        except ValueError:
            current_status = MCPTaskStatus.PENDING

        if current_status not in TERMINAL_TASK_STATUSES:
            updated = await self._update_task_record(
                task_id=record["task_id"],
                tenant_id=tenant_id,
                status=MCPTaskStatus.CANCELLED,
                status_message="Cancelled by request",
                progress=record["progress"],
                preserve_cancelled=False,
            )
            if updated is not None:
                record = updated
            handle = self._running_handles.get(record["task_id"])
            if handle is not None and not handle.done():
                handle.cancel()

        return CancelTaskResult(
            task_id=record["task_id"],
            status=_to_wire_status(record["status"]),
            status_message=record["status_message"] or None,
            created_at=record["created_at"],
            last_updated_at=record["updated_at"],
            ttl=record["ttl_ms"],
            poll_interval=DEFAULT_TASK_POLL_INTERVAL_MS,
        )

    async def list_tasks(
        self,
        *,
        tenant_id: str,
        limit: int = DEFAULT_TASK_LIST_LIMIT,
        cursor: str | None = None,
    ) -> ListTasksResult:
        """Возвращает список задач, принадлежащих исключительно текущему `tenant_id`."""
        safe_limit = max(1, min(MAX_TASK_LIST_LIMIT, int(limit)))
        offset = _parse_cursor_offset(cursor)

        records: list[dict[str, Any]] = []
        db = self._db
        if db is not None and db.is_connected:
            rows = await db.pool.fetch(LIST_MCP_TASKS_SQL, tenant_id, safe_limit + 1, offset)
            records = [self._normalize_record(r) for r in rows]
        else:
            tenant_records = [
                self._normalize_record(r)
                for (rec_tenant, _), r in self._fallback_tasks.items()
                if rec_tenant == tenant_id
            ]
            tenant_records.sort(key=lambda item: item["created_at"], reverse=True)
            records = tenant_records[offset : offset + safe_limit + 1]

        has_more = len(records) > safe_limit
        page_records = records[:safe_limit]
        next_cursor = str(offset + safe_limit) if has_more else None

        tasks = [
            Task(
                task_id=rec["task_id"],
                status=_to_wire_status(rec["status"]),
                status_message=rec["status_message"] or None,
                created_at=rec["created_at"],
                last_updated_at=rec["updated_at"],
                ttl=rec["ttl_ms"],
                poll_interval=DEFAULT_TASK_POLL_INTERVAL_MS,
            )
            for rec in page_records
        ]
        return ListTasksResult(tasks=tasks, next_cursor=next_cursor)

    async def get_task_result(self, task_id: str, *, tenant_id: str) -> dict[str, Any]:
        """Возвращает итоговый payload завершённой задачи для метода `tasks/result`."""
        record = await self._require_task_record(task_id, tenant_id=tenant_id)
        wire_status = _to_wire_status(record["status"])

        if wire_status in ("working", "input_required"):
            raise MCPError(INVALID_PARAMS, f"Task '{record['task_id']}' is still running")
        if wire_status == "cancelled":
            raise MCPError(INVALID_PARAMS, f"Task '{record['task_id']}' was cancelled")
        if wire_status == "failed":
            error_msg = record["error_text"] or record["status_message"] or "Task failed"
            error_payload = {"error": error_msg}
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(error_payload, ensure_ascii=False),
                    }
                ],
                "structuredContent": error_payload,
                "isError": True,
            }

        result_payload = record["result_json"] if record["result_json"] is not None else {}
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result_payload, ensure_ascii=False),
                }
            ],
            "structuredContent": result_payload,
            "isError": False,
        }

    async def shutdown(self) -> None:
        """Корректно отменяет и ожидает завершения всех активных фоновых задач при остановке шлюза."""
        active_tasks = [t for t in self._running_handles.values() if not t.done()]
        for task in active_tasks:
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        self._running_handles.clear()
        self._task_locks.clear()


class TasksExtension(Extension):
    """Расширение протокола MCP (`io.modelcontextprotocol/tasks`) для управления фоновыми задачами."""

    identifier: str = TASKS_EXTENSION_ID

    def __init__(
        self,
        task_manager: TaskManager,
        *,
        default_tenant_id: str = DEFAULT_TENANT_ID,
    ) -> None:
        self._task_manager: TaskManager = task_manager
        self._default_tenant_id: str = default_tenant_id

    def _resolve_tenant_id(self, ctx: ServerRequestContext[Any, Any]) -> str:
        """Извлекает `tenant_id` исключительно из HTTP-состояния аутентификации или ContextVar."""
        req_auth = getattr(getattr(ctx.request, "state", None), "auth", None)
        if req_auth is not None and getattr(req_auth, "tenant_id", None):
            return str(req_auth.tenant_id)
        return get_current_auth_context(default_tenant_id=self._default_tenant_id).tenant_id

    async def _handle_get_task(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: GetTaskRequestParams,
    ) -> GetTaskResult:
        tenant_id = self._resolve_tenant_id(ctx)
        return await self._task_manager.get_task(params.task_id, tenant_id=tenant_id)

    async def _handle_cancel_task(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: CancelTaskRequestParams,
    ) -> CancelTaskResult:
        tenant_id = self._resolve_tenant_id(ctx)
        return await self._task_manager.cancel_task(params.task_id, tenant_id=tenant_id)

    async def _handle_list_tasks(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: PaginatedRequestParams | None,
    ) -> ListTasksResult:
        tenant_id = self._resolve_tenant_id(ctx)
        cursor = params.cursor if params is not None else None
        return await self._task_manager.list_tasks(tenant_id=tenant_id, cursor=cursor)

    async def _handle_get_task_result(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: GetTaskPayloadRequestParams,
    ) -> dict[str, Any]:
        tenant_id = self._resolve_tenant_id(ctx)
        return await self._task_manager.get_task_result(params.task_id, tenant_id=tenant_id)

    def methods(self) -> list[MethodBinding]:
        """Регистрирует 4 метода жизненного цикла задач `tasks/*` для всех версий протокола."""
        return [
            MethodBinding(
                method="tasks/get",
                params_type=GetTaskRequestParams,
                handler=self._handle_get_task,
            ),
            MethodBinding(
                method="tasks/cancel",
                params_type=CancelTaskRequestParams,
                handler=self._handle_cancel_task,
            ),
            MethodBinding(
                method="tasks/list",
                params_type=PaginatedRequestParams,
                handler=self._handle_list_tasks,
            ),
            MethodBinding(
                method="tasks/result",
                params_type=GetTaskPayloadRequestParams,
                handler=self._handle_get_task_result,
            ),
        ]


__all__ = [
    "DEFAULT_TASK_LIST_LIMIT",
    "DEFAULT_TASK_POLL_INTERVAL_MS",
    "DEFAULT_TASK_TTL_MS",
    "MCP_TASK_STATUS_MAP",
    "REDIS_MCP_TASK_PREFIX",
    "TASKS_EXTENSION_ID",
    "TaskManager",
    "TasksExtension",
]
