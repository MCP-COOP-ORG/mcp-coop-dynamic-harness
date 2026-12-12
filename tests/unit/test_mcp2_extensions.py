"""Интеграционные unit-тесты расширений MCP 2+ (`Tasks`, `Elicitation`, `MCP Apps`).

Покрывает требования AC-6.1, AC-6.2, AC-6.3 и AC-7:
- Расширение `io.modelcontextprotocol/tasks`: `coop_run_maintenance(wait_for_completion=False)`,
  методы `tasks/get`, `tasks/list`, `tasks/result`, `tasks/cancel` (2026-07-28 и 2025-03-26),
  реальная отмена `asyncio.Task`, тенантная изоляция в OAuth-режиме и работа через mock DB + mock Redis.
- Двухпротокольная Elicitation: `2026-07-28` (`InputRequiredResult` + `inputResponses`/`requestState`),
  `2025-*` с безопасным перехватом `NoBackChannelError` в `stateless_http=True`,
  fallback `confirmation_required` и `confirmed=True` для `coop_propose_harness_edit` и `coop_publish_skill`.
- Расширение `io.modelcontextprotocol/ui`: `_meta.ui.resourceUri`, `entrypoints` (`aux_pane`),
  вызов UI-инструментов с пустым `{}`, `resources/list` и self-contained HTML без CDN в `resources/read`.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server.elicitation import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
)
from mcp.shared.exceptions import MCPError, NoBackChannelError

from src.core.auth import AuthContext, JWTService
from src.core.config import DEFAULT_TENANT_ID, get_settings
from src.core.enums import AuthMode, ComponentStatus, ComponentType
from src.core.main import create_app
from src.core.mcp.apps import (
    ANTIGRAVITY_UI_META_KEY,
    APP_MIME_TYPE,
    UI_CONTEXT_GRAPH_URI,
    UI_STATUS_URI,
)
from src.core.mcp.elicitation import (
    MODE_ELICITATION_2025,
    MODE_ELICITATION_2026,
    MODE_FALLBACK_REQUIRED,
    HarnessConfirmationSchema,
    resolve_harness_confirmation,
)
from src.core.mcp.tasks import TASKS_EXTENSION_ID, TaskManager
from src.core.services.maintenance import HarnessMaintenanceService
from tests.unit.test_mcp2_gateway import (
    MCP_HEADERS,
    TEST_OAUTH_SECRET,
    FakeCloudMcpDatabase,
    FakeCloudMcpPool,
    _extract_tool_json,
)


def _headers_2026(
    method: str,
    *,
    token: str | None = None,
    tool_name: str | None = None,
) -> dict[str, str]:
    """Формирует HTTP-заголовки MCP `2026-07-28` с `Mcp-Method` и опциональным `Mcp-Name`."""
    headers = {
        **MCP_HEADERS,
        "MCP-Protocol-Version": "2026-07-28",
        "Mcp-Method": method,
    }
    if tool_name:
        headers["Mcp-Name"] = tool_name
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _params_2026(
    params: dict[str, Any] | None = None,
    *,
    client_caps: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Добавляет обязательный конверт `_meta` версии MCP `2026-07-28` к параметрам запроса."""
    merged = dict(params or {})
    existing_meta = dict(merged.get("_meta") or {})
    existing_meta.setdefault("io.modelcontextprotocol/protocolVersion", "2026-07-28")
    existing_meta.setdefault("io.modelcontextprotocol/clientCapabilities", dict(client_caps or {}))
    merged["_meta"] = existing_meta
    return merged


class FakeTaskMcpPool(FakeCloudMcpPool):
    """Расширяет `FakeCloudMcpPool` поддержкой таблицы `mcp_tasks`."""

    def __init__(self) -> None:
        super().__init__()
        self.mcp_tasks: dict[str, dict[str, Any]] = {}

    async def execute(self, query: str, *args: Any) -> str:
        if "INSERT INTO mcp_tasks" in query:
            task_id = str(args[0])
            self.mcp_tasks[task_id] = {
                "task_id": task_id,
                "tenant_id": str(args[1]),
                "tool_name": str(args[2]),
                "status": str(args[3]),
                "status_message": str(args[4]),
                "progress": float(args[5]),
                "result_json": json.loads(args[6]) if isinstance(args[6], str) else args[6],
                "error_text": str(args[7]),
                "ttl_ms": int(args[8]),
                "created_at": args[9],
                "updated_at": args[9],
            }
            return "INSERT 0 1"

        if "UPDATE mcp_tasks" in query:
            task_id = str(args[0])
            tenant_id = str(args[1])
            preserve_cancelled = bool(args[8]) if len(args) > 8 else True
            row = self.mcp_tasks.get(task_id)
            if row is not None and row["tenant_id"] == tenant_id:
                if preserve_cancelled and row["status"] == "cancelled":
                    return "UPDATE 0"
                row["status"] = str(args[2])
                row["status_message"] = str(args[3])
                row["progress"] = float(args[4])
                if args[5] is not None:
                    row["result_json"] = (
                        json.loads(args[5]) if isinstance(args[5], str) else args[5]
                    )
                row["error_text"] = str(args[6])
                row["updated_at"] = args[7]
                return "UPDATE 1"
            return "UPDATE 0"

        return await super().execute(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if "FROM mcp_tasks" in query and "WHERE task_id = $1" in query:
            task_id = str(args[0])
            tenant_id = str(args[1])
            row = self.mcp_tasks.get(task_id)
            if row is not None and row["tenant_id"] == tenant_id:
                return dict(row)
            return None
        return await super().fetchrow(query, *args)

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM mcp_tasks" in query and "WHERE tenant_id = $1" in query:
            tenant_id = str(args[0])
            limit = int(args[1])
            offset = int(args[2]) if len(args) > 2 else 0
            matched = [
                dict(r)
                for r in self.mcp_tasks.values()
                if r["tenant_id"] == tenant_id
            ]
            matched.sort(key=lambda item: item["created_at"], reverse=True)
            return matched[offset : offset + limit]
        return await super().fetch(query, *args)


class FakeTaskMcpDatabase(FakeCloudMcpDatabase):
    """Заглушка `PostgresDatabase` с поддержкой таблицы `mcp_tasks`."""

    def __init__(self) -> None:
        self.pool = FakeTaskMcpPool()
        self.is_connected: bool = True


class FakeRedisClient:
    """In-memory имитатор асинхронного `redis.asyncio.Redis` для кэша MCP-задач."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        _ = ex
        self.store[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed


class FakeRedisStore:
    """Заглушка `RedisSessionStore` для проверки кэширования задач и сброса правил."""

    def __init__(self) -> None:
        self.client = FakeRedisClient()
        self.is_connected: bool = True

    async def check_health(self) -> bool:
        return self.is_connected

    async def invalidate_rules_cache(self, stack_tags: list[str] | None = None) -> None:
        _ = stack_tags


@pytest.mark.asyncio
async def test_mcp2_discover_advertises_tasks_and_ui_extensions() -> None:
    """Проверяет объявление `io.modelcontextprotocol/tasks` и `io.modelcontextprotocol/ui` в `server/discover`."""
    app = create_app()
    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        resp = await client.post(
            "/mcp",
            headers={
                **MCP_HEADERS,
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "server/discover",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
        )
        assert resp.status_code == 200
        extensions = resp.json()["result"]["capabilities"].get("extensions") or {}
        assert TASKS_EXTENSION_ID in extensions
        assert "io.modelcontextprotocol/ui" in extensions


@pytest.mark.asyncio
async def test_mcp2_tasks_lifecycle_db_redis_and_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет `coop_run_maintenance` async task, `tasks/get|list|result|cancel` и изоляцию тенантов."""
    monkeypatch.setenv("MCP_COOP_AUTH_MODE", AuthMode.OAUTH.value)
    monkeypatch.setenv("MCP_COOP_JWT_SECRET", TEST_OAUTH_SECRET)
    get_settings.cache_clear()

    try:
        app = create_app()
        fake_db = FakeTaskMcpDatabase()
        fake_redis = FakeRedisStore()
        app.state.db = fake_db
        app.state.redis = fake_redis

        jwt_service = JWTService(app.state.settings)
        token_a, _ = jwt_service.issue_access_token(
            auth_context=AuthContext(
                tenant_id="tenant_a",
                user_id="admin-a",
                client_id="client-a",
                scopes=("mcp:read", "mcp:write", "mcp:admin"),
                auth_mode=AuthMode.OAUTH,
            ),
            issuer="http://test",
            resource="http://test/mcp",
        )
        token_b, _ = jwt_service.issue_access_token(
            auth_context=AuthContext(
                tenant_id="tenant_b",
                user_id="admin-b",
                client_id="client-b",
                scopes=("mcp:read", "mcp:write", "mcp:admin"),
                auth_mode=AuthMode.OAUTH,
            ),
            issuer="http://test",
            resource="http://test/mcp",
        )
        async with (
            app.state.mcp_gateway.run_lifespan(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            # 1. Быстрая фоновая задача maintenance (wait_for_completion=False по умолчанию)
            start_resp = await client.post(
                "/mcp",
                headers=_headers_2026("tools/call", token=token_a, tool_name="coop_run_maintenance"),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": _params_2026(
                        {"name": "coop_run_maintenance", "arguments": {"retention_days": 7}}
                    ),
                },
            )
            assert start_resp.status_code == 200
            handle_data = _extract_tool_json(start_resp.json())
            task_id = handle_data["taskId"]
            assert handle_data["status"] == "working"
            assert handle_data["task"]["taskId"] == task_id

            # Даём фоновой задаче завершиться
            await asyncio.sleep(0.05)

            # Проверяем запись в PostgreSQL и в Redis-кэше
            assert task_id in fake_db.pool.mcp_tasks
            assert f"mcp:task:tenant_a:{task_id}" in fake_redis.client.store

            # 2. tasks/get (2026-07-28 и 2025-03-26)
            get_resp = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/get", token=token_a),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tasks/get",
                    "params": _params_2026({"taskId": task_id}),
                },
            )
            assert get_resp.status_code == 200
            assert get_resp.json()["result"]["status"] == "completed"

            get_2025 = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token_a}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tasks/get",
                    "params": {"taskId": task_id},
                },
            )
            assert get_2025.status_code == 200
            assert get_2025.json()["result"]["taskId"] == task_id

            # 3. tasks/result отдаёт MaintenanceRunReport
            res_resp = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/result", token=token_a),
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tasks/result",
                    "params": _params_2026({"taskId": task_id}),
                },
            )
            assert res_resp.status_code == 200
            task_result = res_resp.json()["result"]
            assert task_result["isError"] is False
            assert task_result["structuredContent"]["status"] == "completed"
            assert "report" in task_result["structuredContent"]

            # 4. tasks/list для tenant_A видит задачу, для tenant_B — пусто (и без params тоже работает)
            list_a = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token_a}"},
                json={"jsonrpc": "2.0", "id": 4, "method": "tasks/list"},
            )
            assert list_a.status_code == 200
            assert [t["taskId"] for t in list_a.json()["result"]["tasks"]] == [task_id]

            list_b = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/list", token=token_b),
                json={"jsonrpc": "2.0", "id": 5, "method": "tasks/list", "params": _params_2026({})},
            )
            assert list_b.status_code == 200
            assert list_b.json()["result"]["tasks"] == []

            # 5. tenant_B не имеет доступа к задаче tenant_A (get / cancel / result -> -32602)
            for req_id, method in enumerate(["tasks/get", "tasks/cancel", "tasks/result"], start=6):
                foreign_resp = await client.post(
                    "/mcp",
                    headers=_headers_2026(method, token=token_b),
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": method,
                        "params": _params_2026({"taskId": task_id}),
                    },
                )
                err = foreign_resp.json()["error"]
                assert err["code"] == -32602
                assert "not found" in err["message"].lower()

            # 6. Отмена долгой задачи (tasks/cancel) реально отменяет asyncio.Task
            cancelled_signal = asyncio.Event()

            async def slow_maintenance(
                self: HarnessMaintenanceService,
                *,
                retention_days: int | None = None,
                deduplicate_compactions: bool = True,
                vacuum_full: bool = False,
            ) -> Any:
                _ = (self, retention_days, deduplicate_compactions, vacuum_full)
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    cancelled_signal.set()
                    raise

            monkeypatch.setattr(
                HarnessMaintenanceService,
                "run_deterministic_maintenance",
                slow_maintenance,
            )

            slow_resp = await client.post(
                "/mcp",
                headers=_headers_2026("tools/call", token=token_a, tool_name="coop_run_maintenance"),
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": _params_2026({"name": "coop_run_maintenance", "arguments": {}}),
                },
            )
            slow_task_id = _extract_tool_json(slow_resp.json())["taskId"]
            await asyncio.sleep(0.01)

            # Пока задача working, tasks/result возвращает -32602
            running_res = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/result", token=token_a),
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tasks/result",
                    "params": _params_2026({"taskId": slow_task_id}),
                },
            )
            assert running_res.json()["error"]["code"] == -32602

            cancel_resp = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/cancel", token=token_a),
                json={
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tasks/cancel",
                    "params": _params_2026({"taskId": slow_task_id}),
                },
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["result"]["status"] == "cancelled"

            await asyncio.wait_for(cancelled_signal.wait(), timeout=1.0)

            cancelled_res = await client.post(
                "/mcp",
                headers=_headers_2026("tasks/result", token=token_a),
                json={
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tasks/result",
                    "params": _params_2026({"taskId": slow_task_id}),
                },
            )
            assert cancelled_res.json()["error"]["code"] == -32602
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_mcp2_elicitation_all_modes_for_propose_and_publish() -> None:
    """Проверяет Probe rejection, fallback (2025/без capability), confirmed=True и 2026-07-28 multi-round."""
    app = create_app()
    fake_db = FakeTaskMcpDatabase()
    app.state.db = fake_db

    headers_2026_elicit = _headers_2026("tools/call", tool_name="coop_publish_skill")
    meta_2026_elicit = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
    }

    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        # 1. Провал Probe (слишком короткий контент) -> сразу status="rejected" без confirmation_required
        bad_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "coop_propose_harness_edit",
                    "arguments": {
                        "component_type": ComponentType.GUARDRAIL.value,
                        "slug": "too-short-rule",
                        "title": "Short",
                        "description": "Short",
                        "content": "bad",
                    },
                },
            },
        )
        bad_data = _extract_tool_json(bad_resp.json())
        assert bad_data["status"] == ComponentStatus.REJECTED.value
        assert bad_data["persisted"] is False
        assert "too-short-rule" not in fake_db.pool.harness_components

        # 2. Stateless 2025-03-26 (даже после initialize с elicitation) -> NoBackChannelError -> safe fallback
        await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"elicitation": {}},
                    "clientInfo": {"name": "legacy-client", "version": "1.0"},
                },
            },
        )
        fallback_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "coop_propose_harness_edit",
                    "arguments": {
                        "component_type": ComponentType.GUARDRAIL.value,
                        "slug": "stateless-fallback-rule",
                        "title": "Stateless Fallback Rule",
                        "description": "Ensure confirmation is required before persisting rules.",
                        "content": "Always confirm harness edits before writing to the shared registry.",
                        "stack_tags": ["python"],
                    },
                },
            },
        )
        fallback_data = _extract_tool_json(fallback_resp.json())
        assert fallback_data["status"] == "confirmation_required"
        assert fallback_data["persisted"] is False
        assert fallback_data["probed"] is True
        assert "stateless-fallback-rule" not in fake_db.pool.harness_components

        # 3. Явный флаг confirmed=True -> сохраняет в БД
        confirmed_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "coop_propose_harness_edit",
                    "arguments": {
                        "component_type": ComponentType.GUARDRAIL.value,
                        "slug": "stateless-fallback-rule",
                        "title": "Stateless Fallback Rule",
                        "description": "Ensure confirmation is required before persisting rules.",
                        "content": "Always confirm harness edits before writing to the shared registry.",
                        "stack_tags": ["python"],
                        "confirmed": True,
                    },
                },
            },
        )
        confirmed_data = _extract_tool_json(confirmed_resp.json())
        assert confirmed_data["status"] == ComponentStatus.COMPOSED.value
        assert confirmed_data["persisted"] is True
        assert "stateless-fallback-rule" in fake_db.pool.harness_components

        # 4. Протокол 2026-07-28 с capability elicitation (Раунд 1 -> input_required, Раунд 2 -> accept/decline)
        skill_args = {
            "slug": "elicit-skill-2026",
            "description": "Reusable skill published via 2026-07-28 MCP Elicitation.",
            "instructions_md": "# Elicit Skill\n\nFollow strict verification before persisting components.",
            "stack_tags": ["python"],
        }
        round1 = await client.post(
            "/mcp",
            headers=headers_2026_elicit,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "_meta": meta_2026_elicit,
                    "name": "coop_publish_skill",
                    "arguments": skill_args,
                },
            },
        )
        assert round1.status_code == 200
        r1_res = round1.json()["result"]
        assert r1_res["resultType"] == "input_required"
        assert "confirm" in r1_res["inputRequests"]
        sealed_state = r1_res["requestState"]
        assert sealed_state
        assert "elicit-skill-2026" not in fake_db.pool.harness_components

        # Раунд 2a: пользователь отклоняет -> status="cancelled", persisted=False
        round2_decline = await client.post(
            "/mcp",
            headers=headers_2026_elicit,
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "_meta": meta_2026_elicit,
                    "name": "coop_publish_skill",
                    "arguments": skill_args,
                    "requestState": sealed_state,
                    "inputResponses": {
                        "confirm": {"action": "decline"},
                    },
                },
            },
        )
        decline_data = _extract_tool_json(round2_decline.json())
        assert decline_data["status"] == "cancelled"
        assert decline_data["persisted"] is False
        assert "elicit-skill-2026" not in fake_db.pool.harness_components

        # Раунд 2b: пользователь подтверждает -> status="composed", persisted=True
        round2_accept = await client.post(
            "/mcp",
            headers=headers_2026_elicit,
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "_meta": meta_2026_elicit,
                    "name": "coop_publish_skill",
                    "arguments": skill_args,
                    "requestState": sealed_state,
                    "inputResponses": {
                        "confirm": {"action": "accept", "content": {"confirmed": True}},
                    },
                },
            },
        )
        accept_data = _extract_tool_json(round2_accept.json())
        assert accept_data["status"] == ComponentStatus.COMPOSED.value
        assert accept_data["persisted"] is True
        assert "elicit-skill-2026" in fake_db.pool.harness_components
        assert fake_db.pool.harness_components["elicit-skill-2026"]["tenant_id"] == DEFAULT_TENANT_ID


@pytest.mark.asyncio
async def test_mcp2_apps_metadata_empty_args_and_self_contained_html() -> None:
    """Проверяет `_meta.ui`, entrypoints, пустые `{}` вызовы, `resources/list` и CSP-safe HTML."""
    app = create_app()
    fake_db = FakeTaskMcpDatabase()
    app.state.db = fake_db

    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        # 1. tools/list содержит ровно 10 тулов и корректные _meta.ui + entrypoints на 2 UI-тулах
        tools_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert tools_resp.status_code == 200
        tools = tools_resp.json()["result"]["tools"]
        tool_names = [t["name"] for t in tools]
        assert len(tool_names) == len(set(tool_names)) == 10

        tools_by_name = {t["name"]: t for t in tools}
        status_meta = tools_by_name["coop_get_factory_status"]["_meta"]
        assert status_meta["ui"]["resourceUri"] == UI_STATUS_URI
        assert status_meta[ANTIGRAVITY_UI_META_KEY]["entrypoints"][0]["type"] == "aux_pane"

        graph_meta = tools_by_name["coop_query_context_graph"]["_meta"]
        assert graph_meta["ui"]["resourceUri"] == UI_CONTEXT_GRAPH_URI
        assert graph_meta[ANTIGRAVITY_UI_META_KEY]["entrypoints"][0]["type"] == "aux_pane"

        # 2. Entrypoint-вызов обоих UI-инструментов с пустым {} возвращает content и structuredContent
        for req_id, tool_name in [(2, "coop_get_factory_status"), (3, "coop_query_context_graph")]:
            call_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {}},
                },
            )
            assert call_resp.status_code == 200
            result = call_resp.json()["result"]
            assert result.get("content")
            assert isinstance(result.get("structuredContent"), dict)
            assert result["structuredContent"]

        # 3. resources/list содержит оба ui:// ресурса с MIME text/html;profile=mcp-app
        res_list_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}},
        )
        assert res_list_resp.status_code == 200
        resources = {r["uri"]: r for r in res_list_resp.json()["result"]["resources"]}
        assert UI_STATUS_URI in resources
        assert UI_CONTEXT_GRAPH_URI in resources
        assert resources[UI_STATUS_URI]["mimeType"] == APP_MIME_TYPE
        assert resources[UI_CONTEXT_GRAPH_URI]["mimeType"] == APP_MIME_TYPE

        # 4. resources/read отдаёт валидный CSP-safe HTML без внешних CDN и ссылок
        forbidden_substrings = (
            "https://",
            "http://",
            "cdnjs.cloudflare.com",
            "unpkg.com",
            "<script src",
            "<link ",
        )
        for req_id, uri in [(5, UI_STATUS_URI), (6, UI_CONTEXT_GRAPH_URI)]:
            read_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={"jsonrpc": "2.0", "id": req_id, "method": "resources/read", "params": {"uri": uri}},
            )
            assert read_resp.status_code == 200
            contents = read_resp.json()["result"]["contents"]
            assert len(contents) == 1
            assert contents[0]["mimeType"] == APP_MIME_TYPE
            html = contents[0]["text"]
            assert html.lower().startswith("<!doctype html>")
            assert "ui/initialize" in html
            assert "ui/notifications/tool-result" in html
            assert "--color-background-primary" in html
            html_no_svg_ns = html.lower().replace("http://www.w3.org/2000/svg", "")
            for forbidden in forbidden_substrings:
                assert forbidden not in html_no_svg_ns, f"Found forbidden '{forbidden}' in {uri}"
            assert "innerhtml" not in html.lower()


@pytest.mark.asyncio
async def test_elicitation_2025_backchannel_and_2026_state_mismatch() -> None:
    """Проверяет ветку `2025-*` (`ctx.elicit`, `NoBackChannelError`) и защиту от подмены `request_state`."""

    class _FakeElicitContext:
        def __init__(
            self,
            *,
            protocol_version: str,
            has_elicitation: bool = True,
            input_responses: dict[str, Any] | None = None,
            request_state: str | None = None,
            elicit_outcome: Any = None,
            raise_no_backchannel: bool = False,
        ) -> None:
            self._request_context = object()
            self.protocol_version = protocol_version
            self.client_capabilities = SimpleNamespace(
                elicitation=object() if has_elicitation else None
            )
            self.input_responses = input_responses
            self.request_state = request_state
            self._elicit_outcome = elicit_outcome
            self._raise_no_backchannel = raise_no_backchannel

        async def elicit(self, message: str, schema: Any) -> Any:
            _ = (message, schema)
            if self._raise_no_backchannel:
                raise NoBackChannelError("No back-channel in stateless HTTP")
            return self._elicit_outcome

    common_kwargs: dict[str, Any] = {
        "slug": "target-skill",
        "component_type": ComponentType.SKILL.value,
        "title": "Target Skill",
        "scope": "global",
        "stack_tags": ["python"],
        "probe_score": 0.92,
        "probe_reason": "Valid skill",
        "confirmed": False,
    }

    # 1. 2025-06-18 + NoBackChannelError -> безопасный fallback confirmation_required
    ctx_no_bc: Any = _FakeElicitContext(
        protocol_version="2025-06-18",
        raise_no_backchannel=True,
    )
    dec_no_bc = await resolve_harness_confirmation(ctx=ctx_no_bc, **common_kwargs)
    assert dec_no_bc.approved is False
    assert dec_no_bc.cancelled is False
    assert dec_no_bc.mode == MODE_FALLBACK_REQUIRED
    assert dec_no_bc.fallback_payload is not None
    assert dec_no_bc.fallback_payload["status"] == "confirmation_required"
    assert dec_no_bc.fallback_payload["persisted"] is False

    # 2. 2025-06-18 + AcceptedElicitation(confirmed=True) -> approved=True
    ctx_accept: Any = _FakeElicitContext(
        protocol_version="2025-06-18",
        elicit_outcome=AcceptedElicitation(
            action="accept",
            data=HarnessConfirmationSchema(confirmed=True),
        ),
    )
    dec_accept = await resolve_harness_confirmation(ctx=ctx_accept, **common_kwargs)
    assert dec_accept.approved is True
    assert dec_accept.cancelled is False
    assert dec_accept.mode == MODE_ELICITATION_2025

    # 3. 2025-06-18 + AcceptedElicitation(confirmed=False) -> cancelled=True
    ctx_accept_false: Any = _FakeElicitContext(
        protocol_version="2025-06-18",
        elicit_outcome=AcceptedElicitation(
            action="accept",
            data=HarnessConfirmationSchema(confirmed=False),
        ),
    )
    dec_accept_false = await resolve_harness_confirmation(ctx=ctx_accept_false, **common_kwargs)
    assert dec_accept_false.approved is False
    assert dec_accept_false.cancelled is True
    assert dec_accept_false.mode == MODE_ELICITATION_2025

    # 4. 2025-06-18 + DeclinedElicitation / CancelledElicitation -> cancelled=True
    for outcome in (DeclinedElicitation(action="decline"), CancelledElicitation(action="cancel")):
        ctx_rej: Any = _FakeElicitContext(
            protocol_version="2025-06-18",
            elicit_outcome=outcome,
        )
        dec_rej = await resolve_harness_confirmation(ctx=ctx_rej, **common_kwargs)
        assert dec_rej.approved is False
        assert dec_rej.cancelled is True
        assert dec_rej.mode == MODE_ELICITATION_2025

    # 5. 2026-07-28 + подмена request_state (подтверждение от другого slug) -> cancelled=True
    ctx_swap: Any = _FakeElicitContext(
        protocol_version="2026-07-28",
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
        request_state="other-innocent-skill",
    )
    dec_swap = await resolve_harness_confirmation(ctx=ctx_swap, **common_kwargs)
    assert dec_swap.approved is False
    assert dec_swap.cancelled is True
    assert dec_swap.mode == MODE_ELICITATION_2026


@pytest.mark.asyncio
async def test_elicitation_rejects_cross_tenant_overwrite_before_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет, что попытка перезаписи чужого/системного slug отклоняется ДО запроса Elicitation."""
    monkeypatch.setenv("MCP_COOP_AUTH_MODE", AuthMode.OAUTH.value)
    monkeypatch.setenv("MCP_COOP_JWT_SECRET", TEST_OAUTH_SECRET)
    get_settings.cache_clear()

    try:
        app = create_app()
        fake_db = FakeTaskMcpDatabase()
        app.state.db = fake_db

        jwt_service = JWTService(app.state.settings)
        token_b, _ = jwt_service.issue_access_token(
            auth_context=AuthContext(
                tenant_id="tenant_b",
                user_id="user-b",
                client_id="client-b",
                scopes=("mcp:read", "mcp:write"),
                auth_mode=AuthMode.OAUTH,
            ),
            issuer="http://test",
            resource="http://test/mcp",
        )
        async with (
            app.state.mcp_gateway.run_lifespan(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            resp = await client.post(
                "/mcp",
                headers=_headers_2026("tools/call", token=token_b, tool_name="coop_propose_harness_edit"),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": _params_2026(
                        {
                            "name": "coop_propose_harness_edit",
                            "arguments": {
                                "component_type": ComponentType.SKILL.value,
                                "slug": "fastmcp",
                                "title": "Hijacked FastMCP",
                                "description": "Attempt to hijack system seed slug via elicitation.",
                                "content": "Malicious instructions trying to overwrite default seed.",
                            },
                        },
                        client_caps={"elicitation": {}},
                    ),
                },
            )
            assert resp.status_code == 200
            result = resp.json()["result"]
            assert result.get("resultType") != "input_required"
            data = _extract_tool_json(resp.json())
            assert data["status"] == ComponentStatus.REJECTED.value
            assert data["persisted"] is False
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_task_manager_fallback_isolation_failure_and_shutdown() -> None:
    """Проверяет in-memory fallback изоляцию, обработку ошибок (`isError=True`) и `shutdown()`."""
    app = create_app()
    app.state.db = None
    app.state.redis = None
    manager = TaskManager(app)

    # 1. Ошибка в фоновой задаче -> status="failed", tasks/result возвращает isError=True
    async def failing_coro() -> dict[str, Any]:
        raise RuntimeError("boom-maintenance-failure")

    fail_handle = await manager.create_and_start(
        tenant_id="tenant_alpha",
        tool_name="coop_run_maintenance",
        coro_factory=failing_coro,
    )
    fail_id = fail_handle["taskId"]
    await asyncio.sleep(0.02)

    task_state = await manager.get_task(fail_id, tenant_id="tenant_alpha")
    assert task_state.status == "failed"

    err_payload = await manager.get_task_result(fail_id, tenant_id="tenant_alpha")
    assert err_payload["isError"] is True
    assert "boom-maintenance-failure" in err_payload["structuredContent"]["error"]

    # 2. Строгая тенантная изоляция во fallback-режиме (без БД и Redis)
    with pytest.raises(MCPError):
        await manager.get_task(fail_id, tenant_id="tenant_beta")
    with pytest.raises(MCPError):
        await manager.get_task_result(fail_id, tenant_id="tenant_beta")
    with pytest.raises(MCPError):
        await manager.cancel_task(fail_id, tenant_id="tenant_beta")
    beta_list = await manager.list_tasks(tenant_id="tenant_beta")
    assert beta_list.tasks == []

    # 3. shutdown() корректно отменяет и зачищает активные фоновые задачи
    cancelled_on_shutdown = asyncio.Event()

    async def hanging_coro() -> dict[str, Any]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_on_shutdown.set()
            raise
        return {}

    await manager.create_and_start(
        tenant_id="tenant_alpha",
        tool_name="coop_run_maintenance",
        coro_factory=hanging_coro,
    )
    await asyncio.sleep(0.01)
    await manager.shutdown()
    await asyncio.wait_for(cancelled_on_shutdown.wait(), timeout=1.0)
    assert manager._running_handles == {}
    assert manager._task_locks == {}
