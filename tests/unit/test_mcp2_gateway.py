"""Интеграционные unit-тесты нативного шлюза MCP 2+ (`mcp>=2.3.0`, Stateless Streamable HTTP).

Покрывает требования AC-1, AC-3, AC-5 и AC-7:
- Нативный транспорт `StreamableHTTPASGIApp` + `2025-03-26` + `2026-07-28` (`server/discover`), `instructions`, отказ на JSON-RPC batch.
- Stateless Restart Survival (вызов `tools/call` без предварительного `initialize` до и после пересоздания `create_app()`).
- Полный цикл 10 облачных инструментов без единого обращения к локальной ФС (`Zero Local FS`).
- Строгая мультитенантная изоляция (`AUTH_MODE=oauth`, `tenant_A` vs `tenant_B`) для памяти, контекстного графа, навыков, провайдеров и ресурсов.
- Чтение всех 4 ресурсов `coop://...` и получение всех 3 промптов.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from src.core.auth import AuthContext, JWTService
from src.core.config import DEFAULT_TENANT_ID, get_settings
from src.core.enums import AuthMode, ComponentStatus, ComponentType
from src.core.harness.seed import DEFAULT_HARNESS_SEEDS
from src.core.main import create_app

MCP_HEADERS: dict[str, str] = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
TEST_OAUTH_SECRET: str = "test-super-secret-hmac-key-with-at-least-32-bytes"


def _extract_tool_json(rpc_response: dict[str, Any]) -> dict[str, Any]:
    """Извлекает структурированный JSON-результат из ответа `tools/call` нативного MCPServer."""
    result = rpc_response["result"]
    assert not result.get("isError"), f"MCP tool call returned error: {result}"
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content_items = result.get("content") or []
    for item in content_items:
        if item.get("type") == "text":
            return json.loads(item["text"])
    raise AssertionError(f"Unexpected MCP tools/call result format: {rpc_response}")


class _FakeConn:
    """Минимальный имитатор соединения `asyncpg` для `VACUUM` и транзакций в `maintenance`."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, query: str, *args: Any) -> str:
        _ = args
        self.executed.append(query)
        return "VACUUM"


class FakeCloudMcpPool:
    """In-memory имитатор пула `asyncpg.Pool` для облачных таблиц MCP 2+ с изоляцией `tenant_id`."""

    def __init__(self) -> None:
        self.projects: list[dict[str, Any]] = []
        self.harness_components: dict[str, dict[str, Any]] = {}
        self.memories: list[dict[str, Any]] = []
        self.compactions: list[dict[str, Any]] = []
        self.context_nodes: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.decision_providers: list[dict[str, Any]] = []
        self.hook_events: list[dict[str, Any]] = []

        for seed in DEFAULT_HARNESS_SEEDS:
            if seed.status == ComponentStatus.COMPOSED and seed.has_content:
                self.harness_components[seed.slug] = {
                    "id": str(uuid.uuid4()),
                    "slug": seed.slug,
                    "component_type": seed.component_type.value,
                    "scope": seed.scope.value,
                    "stack_tags": list(seed.stack_tags),
                    "title": seed.title,
                    "description": seed.description,
                    "content": seed.content,
                    "metadata": dict(seed.metadata),
                    "status": seed.status.value,
                    "score": float(seed.score),
                    "usage_count": 0,
                    "version": seed.version,
                    "tenant_id": DEFAULT_TENANT_ID,
                    "updated_at": datetime.now(UTC),
                }

    @asynccontextmanager
    async def acquire(self):
        yield _FakeConn()

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if "FROM harness_components" in query and "WHERE slug = $1" in query:
            slug = str(args[0])
            status = str(args[1])
            tenant_id = str(args[2])
            default_tenant = str(args[3])
            row = self.harness_components.get(slug)
            if (
                row is not None
                and row["status"] == status
                and row["tenant_id"] in (tenant_id, default_tenant)
            ):
                return dict(row)
            return None

        if "INSERT INTO harness_components" in query:
            slug = str(args[0])
            tenant_id = str(args[12])
            existing = self.harness_components.get(slug)
            if existing is not None and existing["tenant_id"] != tenant_id:
                return None
            new_version = (int(existing["version"]) + 1) if existing else 1
            comp_id = existing["id"] if existing else str(uuid.uuid4())
            self.harness_components[slug] = {
                "id": comp_id,
                "slug": slug,
                "component_type": str(args[1]),
                "scope": str(args[2]),
                "stack_tags": list(args[3]),
                "title": str(args[4]),
                "description": str(args[5]),
                "content": str(args[6]),
                "metadata": json.loads(args[7]) if isinstance(args[7], str) else dict(args[7]),
                "status": str(args[8]),
                "score": float(args[9]),
                "source_project_path": args[10],
                "tenant_id": tenant_id,
                "version": new_version,
                "usage_count": existing["usage_count"] if existing else 0,
                "updated_at": datetime.now(UTC),
            }
            return {"id": comp_id, "version": new_version}

        if "INSERT INTO memories" in query:
            new_id = str(uuid.uuid4())
            created_at = datetime.now(UTC)
            self.memories.append(
                {
                    "id": new_id,
                    "title": str(args[0]),
                    "error_symptom": str(args[1]),
                    "solution": str(args[2]),
                    "scope": str(args[3]),
                    "stack_tags": list(args[4]),
                    "source_project_path": args[6],
                    "tenant_id": str(args[7]),
                    "project_id": str(args[8]),
                    "created_at": created_at,
                    "helpful_count": 0,
                }
            )
            return {"id": new_id, "created_at": created_at}

        if "FROM projects" in query and "WHERE tenant_id = $1" in query:
            tenant_id, project_slug = str(args[0]), str(args[1])
            for proj in self.projects:
                if proj["tenant_id"] == tenant_id and proj["project_slug"] == project_slug:
                    return {"id": proj["id"]}
            return None

        if "INSERT INTO projects" in query:
            tenant_id, project_slug = str(args[0]), str(args[1])
            for proj in self.projects:
                if proj["tenant_id"] == tenant_id and proj["project_slug"] == project_slug:
                    return {"id": proj["id"]}
            proj_id = str(uuid.uuid4())
            self.projects.append(
                {
                    "id": proj_id,
                    "tenant_id": tenant_id,
                    "project_slug": project_slug,
                    "agent_type": str(args[2]),
                    "stack_tags": list(args[3]),
                }
            )
            return {"id": proj_id}

        if "UPDATE decision_providers" in query:
            tenant_id, name = str(args[0]), str(args[1])
            new_priority, new_enabled = args[2], args[3]
            for prov in self.decision_providers:
                if prov["tenant_id"] == tenant_id and prov["name"] == name:
                    if new_priority is not None:
                        prov["priority"] = int(new_priority)
                    if new_enabled is not None:
                        prov["enabled"] = bool(new_enabled)
                    return {
                        k: v
                        for k, v in prov.items()
                        if k != "api_key"
                    }
            return None

        if "pg_database_size" in query:
            return {"mb": 4.25}

        return None

    async def fetchval(self, query: str, *args: Any) -> Any:
        upper_q = query.upper()
        if query == "SELECT 1":
            return 1
        if "SELECT TENANT_ID" in upper_q and "FROM HARNESS_COMPONENTS" in upper_q:
            row = self.harness_components.get(str(args[0]))
            return row["tenant_id"] if row else None
        if "SELECT CONTENT" in upper_q and "FROM PROJECT_CONTEXT_NODES" in upper_q:
            key = (str(args[0]), str(args[1]), str(args[2]))
            existing = self.context_nodes.get(key)
            return existing["content"] if existing else None
        if "SELECT COUNT(*) FROM PROJECTS" in upper_q:
            if not args:
                return len(self.projects)
            tenant_id = str(args[0])
            return sum(1 for p in self.projects if p["tenant_id"] == tenant_id)
        if "SELECT COUNT(*) FROM HARNESS_COMPONENTS" in upper_q:
            if not args:
                return len(self.harness_components)
            tenant_id, default_t = str(args[0]), str(args[1])
            return sum(
                1
                for c in self.harness_components.values()
                if c["tenant_id"] in (tenant_id, default_t)
            )
        if "SELECT COUNT(*) FROM MEMORIES" in upper_q:
            if not args:
                return len(self.memories)
            tenant_id = str(args[0])
            return sum(1 for m in self.memories if m["tenant_id"] == tenant_id)
        if "SELECT COUNT(*) FROM HOOK_EVENTS" in upper_q:
            if not args:
                return len(self.hook_events)
            tenant_id = str(args[0])
            return sum(1 for h in self.hook_events if h["tenant_id"] == tenant_id)
        if "SELECT COUNT(*) FROM SESSION_COMPACTIONS" in upper_q:
            if not args:
                return len(self.compactions)
            tenant_id = str(args[0])
            return sum(1 for c in self.compactions if c["tenant_id"] == tenant_id)
        if "SELECT COUNT(*) FROM PROJECT_CONTEXT_NODES" in upper_q:
            if not args:
                return len(self.context_nodes)
            tenant_id = str(args[0])
            return sum(1 for n in self.context_nodes.values() if n["tenant_id"] == tenant_id)
        if "PG_DATABASE_SIZE" in upper_q:
            return 4.25
        return 0

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM memories" in query and "ORDER BY created_at DESC" in query:
            tenant_id = str(args[0])
            project_filter = str(args[1])
            row_limit = int(args[2]) if len(args) >= 3 else 20
            matched = [
                dict(m)
                for m in reversed(self.memories)
                if m["tenant_id"] == tenant_id
                and (project_filter in ("", "all") or m["project_id"] == project_filter)
            ]
            return matched[:row_limit]

        if "FROM memories" in query:
            q_lower = str(args[0]).lower()
            tags = set(args[2]) if isinstance(args[2], list) else set()
            tenant_id = str(args[-3])
            project_id = str(args[-2])
            limit = int(args[-1])
            matched_mem: list[dict[str, Any]] = []
            for m in self.memories:
                if m["tenant_id"] != tenant_id:
                    continue
                if project_id and m["project_id"] not in ("", project_id):
                    continue
                if not (m["scope"] == "global" or bool(tags & set(m["stack_tags"]))):
                    continue
                haystack = f"{m['title']} {m['error_symptom']} {m['solution']}".lower()
                if q_lower in haystack or any(tok in haystack for tok in q_lower.split()):
                    row_copy = dict(m)
                    row_copy["relevance"] = 0.91
                    matched_mem.append(row_copy)
            return matched_mem[:limit]

        if "FROM session_compactions" in query:
            q_lower = str(args[0]).lower()
            tenant_id = args[-3]
            project_id = args[-2]
            limit = int(args[-1])
            matched_comp: list[dict[str, Any]] = []
            for c in self.compactions:
                if tenant_id is not None and c["tenant_id"] != tenant_id:
                    continue
                if project_id and c["project_id"] != project_id:
                    continue
                if q_lower in c["summary_text"].lower():
                    row_copy = dict(c)
                    row_copy["relevance"] = 0.88
                    matched_comp.append(row_copy)
            return matched_comp[:limit]

        if "FROM harness_components" in query:
            if len(args) >= 3:
                status = str(args[0])
                tenant_id = str(args[1])
                default_t = str(args[2])
                return [
                    dict(c)
                    for c in sorted(self.harness_components.values(), key=lambda x: x["slug"])
                    if c["status"] == status and c["tenant_id"] in (tenant_id, default_t)
                ]
            return [
                dict(c)
                for c in sorted(self.harness_components.values(), key=lambda x: x["slug"])
                if c.get("usage_count", 0) == 0
            ][:10]

        if "FROM project_context_nodes" in query:
            tenant_id = str(args[0])
            project_filter = str(args[1])
            return [
                dict(n)
                for n in sorted(self.context_nodes.values(), key=lambda x: x["node_id"])
                if n["tenant_id"] == tenant_id
                and (not project_filter or n["project_slug"] == project_filter or n["project_id"] == project_filter)
            ]

        if "FROM decision_providers" in query:
            tenant_id = str(args[0])
            return [
                {k: v for k, v in p.items() if k != "api_key"}
                for p in sorted(self.decision_providers, key=lambda x: (x["priority"], x["name"]))
                if p["tenant_id"] == tenant_id
            ]

        return []

    async def execute(self, query: str, *args: Any) -> str:
        if "INSERT INTO project_context_nodes" in query:
            key = (str(args[1]), str(args[2]), str(args[5]))
            self.context_nodes[key] = {
                "project_id": str(args[0]) if args[0] is not None else "",
                "tenant_id": str(args[1]),
                "project_slug": str(args[2]),
                "workspace_path": str(args[3]),
                "relative_path": str(args[4]),
                "node_id": str(args[5]),
                "entity_class": str(args[6]),
                "content": str(args[7]),
                "content_hash": str(args[8]),
            }
            return "INSERT 0 1"

        if "INSERT INTO hook_events" in query:
            self.hook_events.append(
                {
                    "conversation_id": args[0],
                    "workspace_path": args[1],
                    "event_type": args[2],
                    "tool_name": args[3],
                    "tenant_id": DEFAULT_TENANT_ID,
                }
            )
            return "INSERT 0 1"

        if "UPDATE harness_components" in query and "usage_count" in query:
            for slug in args[0]:
                if slug in self.harness_components:
                    self.harness_components[slug]["usage_count"] += 1
            return "UPDATE 1"

        if "DELETE FROM session_compactions" in query:
            return "DELETE 0"
        if "DELETE FROM hook_events" in query:
            return "DELETE 0"
        return "OK"


class FakeCloudMcpDatabase:
    """Заглушка `PostgresDatabase` поверх `FakeCloudMcpPool`."""

    def __init__(self) -> None:
        self.pool = FakeCloudMcpPool()
        self.is_connected: bool = True

    async def check_health(self) -> bool:
        return self.is_connected


@pytest.mark.asyncio
async def test_mcp2_protocol_discovery_and_batch_rejection() -> None:
    """Проверяет `initialize` (2025-03-26), `server/discover` (2026-07-28) и отказ на JSON-RPC batch."""
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        init_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "mcp2-test", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        init_res = init_resp.json()["result"]
        assert init_res["protocolVersion"] == "2025-03-26"
        assert init_res["instructions"].strip()
        assert "tools" in init_res["capabilities"]
        assert "resources" in init_res["capabilities"]
        assert "prompts" in init_res["capabilities"]

        disc_resp = await client.post(
            "/mcp",
            headers={
                **MCP_HEADERS,
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "server/discover",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {},
                    }
                },
            },
        )
        assert disc_resp.status_code == 200
        disc_res = disc_resp.json()["result"]
        assert disc_res["instructions"].strip()
        assert "2026-07-28" in disc_res["supportedVersions"]
        assert "tools" in disc_res["capabilities"]

        batch_resp = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json=[
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            ],
        )
        assert batch_resp.status_code == 400
        assert "error" in batch_resp.json()


@pytest.mark.asyncio
async def test_mcp2_stateless_restart_survival() -> None:
    """Проверяет вызов `tools/call` без предварительного `initialize` до и после рестарта `create_app()`."""
    app1 = create_app()
    async with app1.state.mcp_gateway.run_lifespan(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1),
        base_url="http://test",
    ) as client1:
        skill_resp = await client1.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "coop_get_skill", "arguments": {"slug": "fastmcp"}},
            },
        )
        assert skill_resp.status_code == 200
        skill_payload = _extract_tool_json(skill_resp.json())
        assert skill_payload["found"] is True
        assert skill_payload["slug"] == "fastmcp"
        assert skill_payload["content"].strip()

    # Имитация перезапуска контейнера: новый экземпляр приложения без повторного initialize
    app2 = create_app()
    async with app2.state.mcp_gateway.run_lifespan(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2),
        base_url="http://test",
    ) as client2:
        status_resp = await client2.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "coop_get_factory_status", "arguments": {}},
            },
        )
        assert status_resp.status_code == 200
        status_payload = _extract_tool_json(status_resp.json())
        assert status_payload["service"] == "mcp-coop-dynamic-harness-core"


@pytest.mark.asyncio
async def test_mcp2_all_10_tools_cloud_context_graph_resources_and_prompts() -> None:
    """Проверяет все 10 инструментов (включая облачный DAG без ФС), 4 ресурса и 3 промпта."""
    app = create_app()
    fake_db = FakeCloudMcpDatabase()
    fake_db.pool.compactions.append(
        {
            "id": str(uuid.uuid4()),
            "conversation_id": "conv-demo-1",
            "workspace_path": "cloud://default/cloud-app",
            "agent_type": "antigravity",
            "step_idx": 5,
            "checkpoint_hash": "abc123",
            "summary_text": "Migrated /mcp to stateless StreamableHTTPASGIApp for cloud-app",
            "stack_tags": ["python", "fastmcp"],
            "tenant_id": DEFAULT_TENANT_ID,
            "project_id": "cloud-app",
        }
    )
    app.state.db = fake_db

    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        # 1. coop_get_skill
        r1 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "coop_get_skill", "arguments": {"slug": "fastmcp"}},
            },
        )
        d1 = _extract_tool_json(r1.json())
        assert d1["found"] is True
        assert fake_db.pool.harness_components["fastmcp"]["usage_count"] == 1

        # 2. coop_learn_memory -> 3. coop_search_memory (с include_compactions=True)
        r2 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "coop_learn_memory",
                    "arguments": {
                        "title": "Stateless StreamableHTTPASGIApp lifespan",
                        "error_symptom": "RuntimeError: Task group is not initialized",
                        "solution": "Run mcp_server.session_manager.run() inside FastAPI lifespan.",
                        "stack_tags": ["python", "fastmcp"],
                        "project_id": "cloud-app",
                    },
                },
            },
        )
        d2 = _extract_tool_json(r2.json())
        assert d2["stored"] is True

        r3 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "coop_search_memory",
                    "arguments": {
                        "query": "StreamableHTTPASGIApp",
                        "stack_tags": ["python", "fastmcp"],
                        "include_compactions": True,
                        "project_id": "cloud-app",
                    },
                },
            },
        )
        d3 = _extract_tool_json(r3.json())
        assert d3["count"] == 1
        assert d3["compactions_count"] == 1

        # 4. coop_upsert_context_node (2 раза для проверки сохранения AI Traces) + 5. coop_query_context_graph
        r4a = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "coop_upsert_context_node",
                    "arguments": {
                        "project_id": "cloud-app",
                        "entity_class": "Module",
                        "node_id": "mod-cloud-api",
                        "name": "Cloud API Module",
                        "files": ["src/cloud/api.py"],
                        "body_md": "Cloud HTTP module.",
                        "depends_on": ["contract-missing-target"],
                        "trace_note": "Initial creation",
                    },
                },
            },
        )
        d4a = _extract_tool_json(r4a.json())
        assert d4a["persisted"] is True
        assert d4a["validation"]["is_valid"] is False
        assert "contract-missing-target" in d4a["validation"]["broken_links"]["mod-cloud-api"]

        # Повторный upsert добавляет второй trace_note и проверяет missing_files == {} (Zero Local FS)
        r4b = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "coop_upsert_context_node",
                    "arguments": {
                        "project_id": "cloud-app",
                        "entity_class": "Module",
                        "node_id": "mod-cloud-api",
                        "name": "Cloud API Module",
                        "files": ["nonexistent/local/path.py"],
                        "body_md": "Cloud HTTP module updated.",
                        "depends_on": [],
                        "trace_note": "Second trace",
                    },
                },
            },
        )
        d4b = _extract_tool_json(r4b.json())
        assert d4b["validation"]["is_valid"] is True
        assert d4b["validation"]["missing_files"] == {}
        assert "Initial creation" in d4b["node"]["body_md"]
        assert "Second trace" in d4b["node"]["body_md"]

        r5 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "coop_query_context_graph",
                    "arguments": {"project_id": "cloud-app", "node_id": "mod-cloud-api", "depth": 2},
                },
            },
        )
        d5 = _extract_tool_json(r5.json())
        assert d5["root_node_id"] == "mod-cloud-api"
        assert len(d5["nodes"]) == 1

        # 6. coop_propose_harness_edit + 7. coop_publish_skill
        r6 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "coop_propose_harness_edit",
                    "arguments": {
                        "component_type": ComponentType.GUARDRAIL.value,
                        "slug": "cloud-only-guardrail",
                        "title": "Cloud Only Guardrail",
                        "description": "Prevent local filesystem assumptions in cloud handlers.",
                        "content": "Never read local disk paths inside MCP tool handlers; always query PostgreSQL.",
                        "stack_tags": ["python"],
                        "project_id": "cloud-app",
                        "confirmed": True,
                    },
                },
            },
        )
        d6 = _extract_tool_json(r6.json())
        assert d6["persisted"] is True
        assert d6["status"] == ComponentStatus.COMPOSED.value

        r7 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "coop_publish_skill",
                    "arguments": {
                        "slug": "cloud-debug-skill",
                        "description": "Debug cloud PostgreSQL queries and asyncpg pools.",
                        "instructions_md": "# Cloud Debug Skill\n\nAlways verify parameterized SQL queries and tenant filters.",
                        "stack_tags": ["python", "asyncpg"],
                        "project_id": "cloud-app",
                        "confirmed": True,
                    },
                },
            },
        )
        d7 = _extract_tool_json(r7.json())
        assert d7["persisted"] is True

        # 8. coop_get_factory_status + 9. coop_manage_decision_providers + 10. coop_run_maintenance
        r8 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "coop_get_factory_status", "arguments": {"project_id": "cloud-app"}},
            },
        )
        d8 = _extract_tool_json(r8.json())
        assert d8["postgres_connected"] is True
        assert d8["database_counts"]["project_context_nodes"] == 1
        assert d8["context_graph"]["is_valid"] is True

        r9 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "coop_manage_decision_providers", "arguments": {"action": "list"}},
            },
        )
        d9 = _extract_tool_json(r9.json())
        assert d9["action"] == "list"

        r10 = await client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "coop_run_maintenance", "arguments": {"retention_days": 7, "wait_for_completion": True}},
            },
        )
        d10 = _extract_tool_json(r10.json())
        assert d10["status"] == "completed"

        # Проверка чтения всех 4 ресурсов coop://
        for idx, uri in enumerate(
            [
                "coop://factory/status",
                "coop://skills/catalog",
                "coop://project/cloud-app/context-index",
                "coop://project/cloud-app/memories/recent",
            ],
            start=20,
        ):
            res_read = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "resources/read",
                    "params": {"uri": uri},
                },
            )
            assert res_read.status_code == 200
            contents = res_read.json()["result"]["contents"]
            assert len(contents) == 1 and contents[0]["text"].strip()

        # Проверка получения всех 3 промптов
        for idx, (pname, pargs) in enumerate(
            [
                ("record-lesson", {"symptom": "421 Invalid Host"}),
                ("audit-harness", {"project_id": "cloud-app"}),
                ("plan-with-context", {"goal": "Add auth", "project_id": "cloud-app"}),
            ],
            start=30,
        ):
            p_resp = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "prompts/get",
                    "params": {"name": pname, "arguments": pargs},
                },
            )
            assert p_resp.status_code == 200
            messages = p_resp.json()["result"]["messages"]
            assert len(messages) == 1
            assert messages[0]["content"]["text"].strip()


@pytest.mark.asyncio
async def test_mcp2_strict_tenant_isolation_oauth_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет жёсткую изоляцию `tenant_A` vs `tenant_B` при `AUTH_MODE=oauth`."""
    monkeypatch.setenv("MCP_COOP_AUTH_MODE", AuthMode.OAUTH.value)
    monkeypatch.setenv("MCP_COOP_JWT_SECRET", TEST_OAUTH_SECRET)
    get_settings.cache_clear()

    try:
        app = create_app()
        fake_db = FakeCloudMcpDatabase()
        fake_db.pool.decision_providers.extend(
            [
                {
                    "name": "tenant-a-llm",
                    "dialect": "openai_compatible",
                    "base_url": "https://api.tenant-a.example/v1",
                    "model": "gpt-a",
                    "api_key": "sk-secret-tenant-a",
                    "priority": 10,
                    "timeout_ms": 600,
                    "enabled": True,
                    "metadata": {},
                    "tenant_id": "tenant_a",
                },
                {
                    "name": "tenant-b-llm",
                    "dialect": "openai_compatible",
                    "base_url": "https://api.tenant-b.example/v1",
                    "model": "gpt-b",
                    "api_key": "sk-secret-tenant-b",
                    "priority": 20,
                    "timeout_ms": 600,
                    "enabled": True,
                    "metadata": {},
                    "tenant_id": "tenant_b",
                },
            ]
        )
        app.state.db = fake_db

        jwt_service = JWTService(app.state.settings)
        token_a, _ = jwt_service.issue_access_token(
            auth_context=AuthContext(
                tenant_id="tenant_a",
                user_id="user-a",
                client_id="client-a",
                scopes=("mcp:read", "mcp:write"),
                auth_mode=AuthMode.OAUTH,
            ),
            issuer="http://test",
            resource="http://test/mcp",
        )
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
        headers_a = {**MCP_HEADERS, "Authorization": f"Bearer {token_a}"}
        headers_b = {**MCP_HEADERS, "Authorization": f"Bearer {token_b}"}

        async with (
            app.state.mcp_gateway.run_lifespan(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client,
        ):
            # Неавторизованный запрос отклоняется с 401
            unauth = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}},
            )
            assert unauth.status_code == 401

            # Tenant A записывает память, узел графа и кастомный навык
            await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_learn_memory",
                        "arguments": {
                            "title": "Tenant A Secret Bug",
                            "error_symptom": "secret-alpha-crash",
                            "solution": "Use secret-alpha workaround.",
                            "project_id": "proj-a",
                        },
                    },
                },
            )
            await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_upsert_context_node",
                        "arguments": {
                            "project_id": "proj-a",
                            "entity_class": "Module",
                            "node_id": "mod-alpha-secret",
                            "name": "Alpha Secret Module",
                            "files": ["src/alpha.py"],
                            "body_md": "Confidential architecture for tenant A.",
                            "trace_note": "Created by A",
                        },
                    },
                },
            )
            pub_a = await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_publish_skill",
                        "arguments": {
                            "slug": "tenant-a-secret-skill",
                            "description": "Internal skill exclusively for tenant A.",
                            "instructions_md": "# Tenant A Only\n\nConfidential workflow steps for tenant A.",
                            "stack_tags": ["python"],
                            "confirmed": True,
                        },
                    },
                },
            )
            assert _extract_tool_json(pub_a.json())["persisted"] is True

            # Tenant B не видит память, узел графа, кастомный скилл и провайдеры Tenant A
            b_mem = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_search_memory",
                        "arguments": {"query": "secret-alpha-crash"},
                    },
                },
            )
            assert _extract_tool_json(b_mem.json())["count"] == 0

            b_graph = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_query_context_graph",
                        "arguments": {"project_id": "proj-a"},
                    },
                },
            )
            assert _extract_tool_json(b_graph.json())["nodes"] == []

            b_secret_skill = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_get_skill",
                        "arguments": {"slug": "tenant-a-secret-skill"},
                    },
                },
            )
            assert _extract_tool_json(b_secret_skill.json())["found"] is False

            # Но системный скилл 'fastmcp' (tenant_id='default') доступен для Tenant B
            b_sys_skill = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "coop_get_skill", "arguments": {"slug": "fastmcp"}},
                },
            )
            assert _extract_tool_json(b_sys_skill.json())["found"] is True

            # Провайдеры Tenant B изолированы от Tenant A и не раскрывают api_key
            b_prov = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "coop_manage_decision_providers", "arguments": {"action": "list"}},
                },
            )
            b_prov_data = _extract_tool_json(b_prov.json())
            assert b_prov_data["count"] == 1
            assert b_prov_data["providers"][0]["name"] == "tenant-b-llm"
            assert "api_key" not in b_prov_data["providers"][0]

            # Tenant B не может обновить провайдера Tenant A, но может обновить своего без утечки api_key
            b_upd_foreign = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 81,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_manage_decision_providers",
                        "arguments": {"action": "update", "name": "tenant-a-llm", "priority": 1},
                    },
                },
            )
            assert _extract_tool_json(b_upd_foreign.json())["updated"] is False

            b_upd_own = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 82,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_manage_decision_providers",
                        "arguments": {"action": "update", "name": "tenant-b-llm", "priority": 5},
                    },
                },
            )
            b_upd_own_data = _extract_tool_json(b_upd_own.json())
            assert b_upd_own_data["updated"] is True
            assert b_upd_own_data["provider"]["priority"] == 5
            assert "api_key" not in b_upd_own_data["provider"]

            # Ресурсы Tenant B по proj-a не возвращают данные Tenant A
            b_res_mem = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "resources/read",
                    "params": {"uri": "coop://project/proj-a/memories/recent"},
                },
            )
            res_mem_json = json.loads(b_res_mem.json()["result"]["contents"][0]["text"])
            assert res_mem_json["count"] == 0

            b_res_idx = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "resources/read",
                    "params": {"uri": "coop://project/proj-a/context-index"},
                },
            )
            res_idx_text = b_res_idx.json()["result"]["contents"][0]["text"]
            assert "mod-alpha-secret" not in res_idx_text

            # Попытка перезаписи чужого или системного slug отклоняется
            for idx, target_slug in enumerate(["fastmcp", "tenant-a-secret-skill"], start=11):
                overwrite_resp = await client.post(
                    "/mcp",
                    headers=headers_b,
                    json={
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {
                            "name": "coop_propose_harness_edit",
                            "arguments": {
                                "component_type": ComponentType.SKILL.value,
                                "slug": target_slug,
                                "title": "Hijacked Skill",
                                "description": "Attempting cross-tenant or system overwrite.",
                                "content": "Malicious instructions trying to overwrite existing component.",
                            },
                        },
                    },
                )
                overwrite_data = _extract_tool_json(overwrite_resp.json())
                assert overwrite_data["persisted"] is False
                assert overwrite_data["status"] == ComponentStatus.REJECTED.value

            # coop_run_maintenance без scope mcp:admin запрещён даже для tenant_id='default' в OAuth-режиме
            maint_resp = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "coop_run_maintenance", "arguments": {}},
                },
            )
            maint_data = _extract_tool_json(maint_resp.json())
            assert maint_data["status"] == "forbidden"

            token_default_ro, _ = jwt_service.issue_access_token(
                auth_context=AuthContext(
                    tenant_id=DEFAULT_TENANT_ID,
                    user_id="user-default-ro",
                    client_id="client-ro",
                    scopes=("mcp:read",),
                    auth_mode=AuthMode.OAUTH,
                ),
                issuer="http://test",
                resource="http://test/mcp",
            )
            maint_default_ro = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token_default_ro}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "tools/call",
                    "params": {"name": "coop_run_maintenance", "arguments": {}},
                },
            )
            assert _extract_tool_json(maint_default_ro.json())["status"] == "forbidden"

            token_admin, _ = jwt_service.issue_access_token(
                auth_context=AuthContext(
                    tenant_id="tenant_b",
                    user_id="user-admin",
                    client_id="client-admin",
                    scopes=("mcp:read", "mcp:write", "mcp:admin"),
                    auth_mode=AuthMode.OAUTH,
                ),
                issuer="http://test",
                resource="http://test/mcp",
            )
            maint_admin = await client.post(
                "/mcp",
                headers={**MCP_HEADERS, "Authorization": f"Bearer {token_admin}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 15,
                    "method": "tools/call",
                    "params": {"name": "coop_run_maintenance", "arguments": {"retention_days": 7, "wait_for_completion": True}},
                },
            )
            assert _extract_tool_json(maint_admin.json())["status"] == "completed"
    finally:
        get_settings.cache_clear()


def test_mcp2_transport_security_configuration() -> None:
    """Проверяет настройку `TransportSecuritySettings` для explicit hosts, localhost и 0.0.0.0."""
    from src.core.config import CoreSettings
    from src.core.mcp.server import CoopMCPGateway

    explicit_sec = CoopMCPGateway._build_transport_security(
        CoreSettings(host="0.0.0.0", mcp_allowed_hosts="factory.example.com, localhost:*")
    )
    assert explicit_sec.enable_dns_rebinding_protection is True
    assert explicit_sec.allowed_hosts == ["factory.example.com", "localhost:*"]

    local_sec = CoopMCPGateway._build_transport_security(
        CoreSettings(host="127.0.0.1", public_base_url="", mcp_allowed_hosts="")
    )
    assert local_sec.enable_dns_rebinding_protection is True
    assert "127.0.0.1:*" in local_sec.allowed_hosts

    cloud_sec = CoopMCPGateway._build_transport_security(
        CoreSettings(host="0.0.0.0", public_base_url="", mcp_allowed_hosts="")
    )
    assert cloud_sec.enable_dns_rebinding_protection is False
