"""Комплексные тесты Cloud Hooks (5 фаз + PreToolUse + изоляция тенантов) и тонкого плагина `mcp-coop` (План 4)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.core.auth import AuthContext, JWTService
from src.core.config import DEFAULT_TENANT_ID, CoreSettings
from src.core.db.redis_client import SessionLastError
from src.core.enums import (
    AuthMode,
    ComponentStatus,
    ComponentType,
    MCPToolName,
    RedisFlag,
    SessionMetaField,
)
from src.core.harness.seed import DEFAULT_HARNESS_SEEDS
from src.core.main import create_app

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
PLUGINS_DIR: Path = REPO_ROOT / "plugins" / "mcp-coop"
AGENTS_PLUGINS_DIR: Path = REPO_ROOT / ".agents" / "plugins" / "mcp-coop"
TEST_OAUTH_SECRET: str = "test-cloud-hooks-oauth-secret-key-at-least-32b"


class _FakeConn:
    """Минимальное asyncpg-совместимое соединение для тестов Cloud Hooks."""

    async def execute(self, query: str, *args: Any) -> str:
        _ = (query, args)
        return "OK"


class FakeCloudHooksPool:
    """In-memory имитатор пула `asyncpg.Pool` для проверки облачных хуков и тенантной изоляции."""

    def __init__(self) -> None:
        self.projects: list[dict[str, Any]] = []
        self.context_nodes: list[dict[str, Any]] = []
        self.harness_components: dict[str, dict[str, Any]] = {}
        self.memories: list[dict[str, Any]] = []
        self.compaction_rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.hook_events: list[tuple[Any, ...]] = []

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
                }

    @asynccontextmanager
    async def acquire(self):
        yield _FakeConn()

    async def execute(self, query: str, *args: Any) -> str:
        if "INSERT INTO hook_events" in query:
            self.hook_events.append(args)
        return "INSERT 0 1"

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if "FROM projects" in query and "stack_tags, profile_overrides" in query:
            req_tenant = str(args[0])
            req_project = str(args[1])
            req_ws = str(args[2])
            for proj in self.projects:
                if str(proj.get("tenant_id") or DEFAULT_TENANT_ID) != req_tenant:
                    continue
                if (req_project and proj.get("project_slug") == req_project) or (
                    req_ws and proj.get("workspace_path") == req_ws
                ):
                    return {
                        "stack_tags": proj.get("stack_tags", ["global"]),
                        "profile_overrides": proj.get("profile_overrides", {}),
                        "project_slug": proj.get("project_slug", ""),
                    }
            return None

        if "FROM harness_components" in query and "WHERE slug = $1" in query:
            slug = str(args[0])
            status = str(args[1])
            tenant_id = str(args[2])
            default_tenant = str(args[3])
            comp = self.harness_components.get(slug)
            if comp and comp["status"] == status and comp["tenant_id"] in (tenant_id, default_tenant):
                return dict(comp)
            return None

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

        if "INSERT INTO session_compactions" in query:
            conv_id = str(args[0])
            ckpt_hash = str(args[4])
            key = (conv_id, ckpt_hash)
            if key in self.compaction_rows:
                return None
            new_id = str(uuid.uuid4())
            self.compaction_rows[key] = {
                "id": new_id,
                "conversation_id": conv_id,
                "workspace_path": str(args[1]),
                "agent_type": str(args[2]),
                "step_idx": int(args[3]),
                "checkpoint_hash": ckpt_hash,
                "summary_text": str(args[5]),
                "stack_tags": list(args[6]),
                "tenant_id": str(args[9]),
                "project_id": str(args[10]),
                "relevance": 0.9,
            }
            return {"id": new_id}

        return None

    async def fetchval(self, query: str, *args: Any) -> Any:
        _ = (query, args)
        return 0

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM project_context_nodes" in query:
            req_tenant = str(args[0])
            req_project = str(args[1])
            req_ws = str(args[2])
            return [
                dict(node)
                for node in self.context_nodes
                if str(node.get("tenant_id") or DEFAULT_TENANT_ID) == req_tenant
                and (
                    (req_project and node.get("project_slug") == req_project)
                    or (req_ws and node.get("workspace_path") == req_ws)
                )
            ]

        if "FROM harness_components" in query and "hook_events" in query:
            arg_list = list(args)
            comp_type = str(arg_list[0])
            status = str(arg_list[1])
            scope_val = str(arg_list[2])
            enabled_list = set(arg_list[3]) if isinstance(arg_list[3], list) else set()
            disabled_list = set(arg_list[4]) if isinstance(arg_list[4], list) else set()
            req_tags = set(arg_list[5]) if isinstance(arg_list[5], list) else set()
            event_val = str(arg_list[6])
            is_semantic = "execution_mode', 'always') = 'semantic'" in query
            req_tenant = str(arg_list[-1]) if arg_list else DEFAULT_TENANT_ID
            out: list[dict[str, Any]] = []
            for comp in self.harness_components.values():
                if comp["component_type"] != comp_type:
                    continue
                if comp["slug"] in disabled_list:
                    continue
                if comp["tenant_id"] not in (req_tenant, DEFAULT_TENANT_ID):
                    continue
                meta = comp.get("metadata") or {}
                hook_events = meta.get("hook_events") or (
                    [meta.get("hook_event")] if meta.get("hook_event") else []
                )
                if event_val not in hook_events:
                    continue
                exec_mode = str(meta.get("execution_mode") or "always")
                if is_semantic:
                    if exec_mode != "semantic" or comp["status"] != status:
                        continue
                else:
                    if comp["slug"] not in enabled_list:
                        if comp["status"] != status or exec_mode != "always":
                            continue
                        if comp["scope"] != scope_val and not (set(comp["stack_tags"]) & req_tags):
                            continue
                out.append({**comp, "relevance": 0.8})
            return out

        if "FROM harness_components" in query and "execution_mode', 'always') = 'semantic'" in query:
            arg_list = list(args)
            comp_types = set(arg_list[0]) if isinstance(arg_list[0], list) else set()
            status = str(arg_list[1])
            req_tags = set(arg_list[5]) if len(arg_list) > 5 and isinstance(arg_list[5], list) else set()
            query_text = str(arg_list[6]).lower() if len(arg_list) > 6 else ""
            limit = int(arg_list[-1]) if arg_list else 10
            q_tokens = {tok for tok in re.findall(r"[a-z0-9_-]+", query_text) if len(tok) >= 3}
            out = []
            for comp in self.harness_components.values():
                if comp["component_type"] not in comp_types or comp["status"] != status:
                    continue
                if comp["scope"] != "global" and not (set(comp["stack_tags"]) & req_tags):
                    continue
                meta = comp.get("metadata") or {}
                if str(meta.get("execution_mode") or "always") != "semantic":
                    continue
                haystack = f"{comp['slug']} {comp['title']} {comp['description']}".lower()
                overlap = sum(1 for tok in q_tokens if tok in haystack)
                if overlap > 0:
                    rel = min(0.38, 0.28 + 0.03 * overlap)
                    out.append({**comp, "vector_score": 0.0, "relevance": rel})
            out.sort(key=lambda item: (-item["relevance"], item["slug"]))
            return out[:limit]

        if "FROM harness_components" in query and "WHERE component_type = $1" in query and "tenant_id IN ($3, 'default')" in query:
            comp_type = str(args[0])
            status = str(args[1])
            req_tenant = str(args[2])
            disabled = set(args[3]) if len(args) > 3 and isinstance(args[3], list) else set()
            matched = [
                dict(comp)
                for comp in self.harness_components.values()
                if comp["component_type"] == comp_type
                and comp["status"] == status
                and comp["tenant_id"] in (req_tenant, DEFAULT_TENANT_ID)
                and comp["slug"] not in disabled
            ]
            matched.sort(key=lambda item: (item["tenant_id"] != req_tenant, -float(item["score"]), item["slug"]))
            return matched

        if "FROM memories" in query:
            arg_list = list(args)
            q_lower = str(arg_list[0]).lower()
            req_tenant = str(arg_list[3]) if len(arg_list) >= 6 else DEFAULT_TENANT_ID
            req_project = str(arg_list[4]) if len(arg_list) >= 6 else ""
            limit = int(arg_list[-1]) if arg_list else 5
            out: list[dict[str, Any]] = []
            for mem in self.memories:
                if mem["tenant_id"] != req_tenant:
                    continue
                if req_project and mem["project_id"] not in ("", req_project):
                    continue
                haystack = f"{mem['title']} {mem['error_symptom']} {mem['solution']}".lower()
                if any(tok in haystack for tok in q_lower.split() if tok):
                    out.append({**mem, "relevance": 0.92})
            return out[:limit]

        return []


class FakeCloudPostgresDatabase:
    """Обёртка над `FakeCloudHooksPool`, совместимая с `PostgresDatabase`."""

    def __init__(self) -> None:
        self.pool = FakeCloudHooksPool()
        self.is_connected = True

    async def check_health(self) -> bool:
        return True


class FakeCloudRedisStore:
    """In-memory имитатор `RedisSessionStore` с поддержкой `record_tool_frequency` и изоляции ключей."""

    def __init__(self) -> None:
        self.is_connected = True
        self.meta: dict[str, dict[str, str]] = {}
        self.last_errors: dict[str, SessionLastError] = {}
        self.fail_counts: dict[str, int] = {}
        self.tool_freq: dict[str, dict[str, int]] = {}
        self.compaction_ckpt: dict[str, tuple[str, int]] = {}

    async def check_health(self) -> bool:
        return True

    async def init_session(self, conversation_id: str, workspace_path: str) -> None:
        self.meta.setdefault(conversation_id, {})["workspace_path"] = workspace_path
        self.meta[conversation_id].setdefault(SessionMetaField.RESOLVED_ERROR.value, RedisFlag.FALSE.value)
        self.meta[conversation_id].setdefault(SessionMetaField.REFLECTION_PROMPTED.value, RedisFlag.FALSE.value)

    async def get_session_meta(self, conversation_id: str) -> dict[str, str]:
        return dict(self.meta.get(conversation_id, {}))

    async def set_session_meta_field(self, conversation_id: str, field: SessionMetaField, value: str) -> None:
        self.meta.setdefault(conversation_id, {})[field.value] = value

    async def update_session_meta(self, conversation_id: str, updates: dict[str, str]) -> None:
        self.meta.setdefault(conversation_id, {}).update(updates)

    async def record_tool_frequency(self, conversation_id: str, tool_name: str) -> int:
        bucket = self.tool_freq.setdefault(conversation_id, {})
        key = tool_name.strip().lower() or "unknown"
        bucket[key] = bucket.get(key, 0) + 1
        return bucket[key]

    async def record_tool_failure(self, conversation_id: str, error: SessionLastError) -> int:
        self.last_errors[conversation_id] = error
        self.fail_counts[conversation_id] = self.fail_counts.get(conversation_id, 0) + 1
        self.meta.setdefault(conversation_id, {})[SessionMetaField.RESOLVED_ERROR.value] = RedisFlag.FALSE.value
        return self.fail_counts[conversation_id]

    async def mark_error_resolved(self, conversation_id: str, recovery_command: str = "") -> dict[str, str] | None:
        _ = recovery_command
        err = self.last_errors.pop(conversation_id, None)
        if err is None:
            return None
        self.meta.setdefault(conversation_id, {})[SessionMetaField.RESOLVED_ERROR.value] = RedisFlag.TRUE.value
        return {"tool_name": err.tool_name}

    async def get_last_error(self, conversation_id: str) -> SessionLastError | None:
        return self.last_errors.get(conversation_id)

    async def mark_reflection_prompted(self, conversation_id: str) -> None:
        self.meta.setdefault(conversation_id, {})[SessionMetaField.REFLECTION_PROMPTED.value] = RedisFlag.TRUE.value

    async def get_last_compaction_checkpoint(self, conversation_id: str) -> tuple[str | None, int | None]:
        return self.compaction_ckpt.get(conversation_id, (None, None))

    async def record_compaction_checkpoint(self, conversation_id: str, ckpt_hash: str, step_idx: int) -> None:
        self.compaction_ckpt[conversation_id] = (ckpt_hash, step_idx)

    async def get_cached_decision(self, digest: str) -> Any:
        _ = digest
        return None

    async def set_cached_decision(self, digest: str, payload: dict[str, Any]) -> None:
        _ = (digest, payload)

    async def get_cached_rules_bundle(self, stack_tags: list[str]) -> Any:
        _ = stack_tags
        return None

    async def cache_rules_bundle(self, stack_tags: list[str], payload: dict[str, Any]) -> None:
        _ = (stack_tags, payload)

    async def get_consecutive_failure_count(self, conversation_id: str, tool_name: str, command: str) -> int:
        _ = (conversation_id, tool_name, command)
        return 0


def _build_cloud_app(
    *,
    auth_mode: AuthMode = AuthMode.DEV,
) -> tuple[Any, FakeCloudPostgresDatabase, FakeCloudRedisStore]:
    app = create_app()
    settings = CoreSettings(
        auth_mode=auth_mode,
        jwt_secret=TEST_OAUTH_SECRET,
    )
    fake_db = FakeCloudPostgresDatabase()
    fake_redis = FakeCloudRedisStore()
    app.state.settings = settings
    app.state.db = fake_db
    app.state.redis = fake_redis
    app.state.compaction_store._db = fake_db
    return app, fake_db, fake_redis


@pytest.mark.asyncio
async def test_cloud_hooks_five_phases_zero_fs_and_tenant_isolation() -> None:
    """Проверяет все 5 облачных хуков с `(tenant_id, project_id)`, без локальной ФС и с изоляцией тенантов."""
    app, fake_db, fake_redis = _build_cloud_app(auth_mode=AuthMode.DEV)
    fake_db.pool.projects.append(
        {
            "tenant_id": "acme",
            "project_slug": "cloud-proj",
            "workspace_path": "",
            "stack_tags": ["python", "fastapi", "postgresql"],
            "profile_overrides": {},
        }
    )
    fake_db.pool.context_nodes.append(
        {
            "tenant_id": "acme",
            "project_slug": "cloud-proj",
            "workspace_path": "",
            "node_id": "mod-cloud-gateway",
            "entity_class": "Module",
            "content": "---\nid: mod-cloud-gateway\nname: Cloud MCP Gateway\n---\n",
        }
    )
    # Тенантный guardrail только для acme
    fake_db.pool.harness_components["acme-block-deploy"] = {
        "id": str(uuid.uuid4()),
        "slug": "acme-block-deploy",
        "component_type": ComponentType.GUARDRAIL.value,
        "scope": "global",
        "stack_tags": ["global"],
        "title": "Acme Deploy Guardrail",
        "description": "Block prod deploy for Acme tenant.",
        "content": "Deny deploy-prod",
        "metadata": {
            "matcher": "run_command",
            "pattern": r"deploy-prod",
            "action": "deny",
            "reason": "Acme policy forbids direct deploy-prod.",
        },
        "status": ComponentStatus.COMPOSED.value,
        "score": 1.0,
        "usage_count": 0,
        "version": 1,
        "tenant_id": "acme",
    }

    acme_headers = {
        "X-Tenant-ID": "acme",
        "X-MCP-Coop-Project": "cloud-proj",
        "X-MCP-Coop-Client": "thin-plugin",
    }
    beta_headers = {
        "X-Tenant-ID": "beta",
        "X-MCP-Coop-Project": "cloud-proj",
        "X-MCP-Coop-Client": "thin-plugin",
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. SessionStart (thin-plugin, без _syncFiles, context_index_md из БД, $7/$8 в hook_events)
        resp_ss = await client.post(
            "/api/hooks/session-start",
            headers=acme_headers,
            json={"conversationId": "conv-1"},
        )
        assert resp_ss.status_code == 200
        ss_data = resp_ss.json()
        assert "_syncFiles" not in ss_data
        sys_text = ss_data["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "Project=cloud-proj" in sys_text
        assert "coop_get_skill" in sys_text
        assert "mod-cloud-gateway" in sys_text
        assert "acme:conv-1" in fake_redis.meta
        assert fake_db.pool.hook_events[-1][6] == "acme"
        assert fake_db.pool.hook_events[-1][7] == "cloud-proj"

        # 2. PreToolUse: аналитика + счётчик вызовов в Redis
        for expected_calls in (1, 2):
            resp_safe = await client.post(
                "/api/hooks/pre-tool-use",
                headers=acme_headers,
                json={
                    "conversationId": "conv-1",
                    "toolName": "run_command",
                    "toolArgs": {"CommandLine": "pytest -q"},
                },
            )
            assert resp_safe.status_code == 200
            assert resp_safe.json()["decision"] == "allow"
            last_tel = json.loads(fake_db.pool.hook_events[-1][5])["_telemetry"]
            assert last_tel["tool_metrics"]["intent_category"] == "shell_exec"
            assert last_tel["tool_metrics"]["risk_level"] == "medium"
            assert last_tel["tool_metrics"]["session_call_count"] == expected_calls

        # 3. PreToolUse: деструктивная команда -> deny + critical
        resp_deny = await client.post(
            "/api/hooks/pre-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "rm -rf /"},
            },
        )
        assert resp_deny.status_code == 200
        assert resp_deny.json()["decision"] == "deny"
        assert json.loads(fake_db.pool.hook_events[-1][5])["_telemetry"]["tool_metrics"]["risk_level"] == "critical"

        # 4. PreToolUse: чувствительный путь -> ask (cloud-sensitive-path-guard)
        resp_env = await client.post(
            "/api/hooks/pre-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "write_file",
                "toolArgs": {"Path": ".env.production", "Content": "SECRET=1"},
            },
        )
        assert resp_env.status_code == 200
        assert resp_env.json()["decision"] == "ask"
        env_tel = json.loads(fake_db.pool.hook_events[-1][5])["_telemetry"]
        assert "cloud-sensitive-path-guard" in env_tel["tool_metrics"]["guardrail_hits"]

        # 5. PreToolUse: кастомный guardrail изолирован по тенанту (блокирует acme, пропускает beta)
        resp_acme_guard = await client.post(
            "/api/hooks/pre-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "deploy-prod --force"},
            },
        )
        assert resp_acme_guard.json()["decision"] == "deny"
        assert "Acme policy" in resp_acme_guard.json()["reason"]

        resp_beta_guard = await client.post(
            "/api/hooks/pre-tool-use",
            headers=beta_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "deploy-prod --force"},
            },
        )
        assert resp_beta_guard.json()["decision"] != "deny"

        # 6. PostToolUse: ошибка -> успех + маскировка секретов в hook_events + изоляция Redis
        resp_err = await client.post(
            "/api/hooks/post-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "pytest", "access_token": "super-secret-jwt"},
                "error": "ModuleNotFoundError: foo",
            },
        )
        assert resp_err.status_code == 200
        stored_payload = json.loads(fake_db.pool.hook_events[-1][4])
        assert stored_payload["toolArgs"]["access_token"] == "***REDACTED***"

        resp_ok = await client.post(
            "/api/hooks/post-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "pytest"},
            },
        )
        assert resp_ok.status_code == 200
        assert fake_redis.meta["acme:conv-1"][SessionMetaField.RESOLVED_ERROR.value] == RedisFlag.TRUE.value
        assert "beta:conv-1" not in fake_redis.meta

        # 7. PreInvocation: пост-компакт ре-гидратация из project_context_nodes и RAG-подсказки coop_get_skill
        resp_pre_inv = await client.post(
            "/api/hooks/pre-invocation",
            headers=acme_headers,
            json={
                "conversationId": "conv-1",
                "prompt": "Configure response_model for new HTTP endpoint",
                "transcript_tail": (
                    "# Resuming from a compaction\n"
                    "<summary>\nMigrated cloud hooks to tenant_id and project_id.\n</summary>\n"
                ),
            },
        )
        assert resp_pre_inv.status_code == 200
        pre_steps = resp_pre_inv.json().get("injectSteps", [])
        sys_msgs = [s["systemMessage"]["systemMessage"] for s in pre_steps if "systemMessage" in s]
        eph_msgs = [s["ephemeralMessage"] for s in pre_steps if "ephemeralMessage" in s]
        assert any("[Post-Compaction Re-Hydration]" in m and "mod-cloud-gateway" in m for m in sys_msgs)
        assert any("coop://project/cloud-proj/context-index" in m for m in sys_msgs)
        assert any("coop_get_skill(slug=" in m for m in eph_msgs)

        # 8. Stop: требует coop_learn_memory при resolved_error="1"
        resp_stop = await client.post(
            "/api/hooks/stop",
            headers=acme_headers,
            json={"conversationId": "conv-1"},
        )
        assert resp_stop.status_code == 200
        stop_data = resp_stop.json()
        assert stop_data["decision"] == "continue"
        assert "coop_learn_memory" in stop_data["reason"]


def test_bridge_scripts_permissions_fail_open_and_header_forwarding() -> None:
    """Проверяет права `+x`, fail-open `{}` за ≤3.5с и проброс заголовков через `bridge.sh`."""
    for script_path in (
        PLUGINS_DIR / "hooks" / "bridge.sh",
        AGENTS_PLUGINS_DIR / "hooks" / "bridge.sh",
    ):
        assert script_path.is_file()
        assert os.access(script_path, os.X_OK), f"{script_path} must be executable (+x)"

        # 1. Fail-open на заведомо закрытом порту
        started = time.perf_counter()
        proc_fail = subprocess.run(
            ["./hooks/bridge.sh", "pre-invocation"],
            cwd=script_path.parents[1],
            input=json.dumps({"conversationId": "conv-offline"}),
            text=True,
            capture_output=True,
            env={**os.environ, "MCP_COOP_URL": "http://127.0.0.1:59999"},
            timeout=5,
            check=False,
        )
        elapsed = time.perf_counter() - started
        assert proc_fail.returncode == 0
        assert proc_fail.stdout.strip() == "{}"
        assert elapsed < 3.5

    # 2. Локальный HTTP сервер для проверки заголовков и тела ответа
    captured: dict[str, Any] = {}

    class _MockHookHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            captured["path"] = self.path
            captured["client"] = self.headers.get("X-MCP-Coop-Client")
            captured["project"] = self.headers.get("X-MCP-Coop-Project")
            captured["auth"] = self.headers.get("Authorization")
            captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            resp_bytes = json.dumps({"decision": "allow"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.end_headers()
            self.wfile.write(resp_bytes)

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

    server = HTTPServer(("127.0.0.1", 0), _MockHookHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        proc_ok = subprocess.run(
            ["./hooks/bridge.sh", "pre-tool-use"],
            cwd=PLUGINS_DIR,
            input=json.dumps({"conversationId": "conv-live", "toolName": "run_command"}),
            text=True,
            capture_output=True,
            env={
                **os.environ,
                "MCP_COOP_URL": f"http://127.0.0.1:{port}",
                "MCP_COOP_PROJECT_ID": "demo-repo",
                "MCP_COOP_TOKEN": "tok-xyz",
            },
            timeout=5,
            check=False,
        )
        assert proc_ok.returncode == 0
        assert json.loads(proc_ok.stdout) == {"decision": "allow"}
        assert captured["path"] == "/api/hooks/pre-tool-use"
        assert captured["client"] == "thin-plugin"
        assert captured["project"] == "demo-repo"
        assert captured["auth"] == "Bearer tok-xyz"
        assert captured["body"]["toolName"] == "run_command"
    finally:
        server.server_close()
        thread.join(timeout=2)


def test_thin_plugin_structure_and_sync_invariants() -> None:
    """Проверяет байтовую идентичность плагинов, отсутствие `AGENTS.md` и соответствие AC-4."""
    expected_rel_paths = {
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "hooks/bridge.sh",
        "skills/mcp-coop/SKILL.md",
    }
    plugins_files = {
        str(p.relative_to(PLUGINS_DIR))
        for p in PLUGINS_DIR.rglob("*")
        if p.is_file()
    }
    agents_files = {
        str(p.relative_to(AGENTS_PLUGINS_DIR))
        for p in AGENTS_PLUGINS_DIR.rglob("*")
        if p.is_file()
    }
    assert plugins_files == expected_rel_paths
    assert agents_files == expected_rel_paths

    for rel in expected_rel_paths:
        assert (PLUGINS_DIR / rel).read_bytes() == (AGENTS_PLUGINS_DIR / rel).read_bytes()

    assert not (AGENTS_PLUGINS_DIR / "rules").exists()
    assert not (AGENTS_PLUGINS_DIR / "skills" / "coop-orchestrator").exists()

    plugin_manifest = json.loads((PLUGINS_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_manifest["name"] == "mcp-coop"
    assert plugin_manifest["displayName"] == "MCP-COOP Dynamic Harness"

    mcp_cfg = json.loads((PLUGINS_DIR / "mcp_config.json").read_text(encoding="utf-8"))
    assert "harness" in mcp_cfg["mcpServers"]
    assert "harness-factory" not in mcp_cfg["mcpServers"]
    assert max(len(f"mcp_mcp-coop_harness_{tool.value}") for tool in MCPToolName) <= 60

    hooks_raw = (PLUGINS_DIR / "hooks.json").read_text(encoding="utf-8")
    assert "run-hook.sh" not in hooks_raw
    assert "src/cli" not in hooks_raw
    hooks_cfg = json.loads(hooks_raw)["mcp-coop"]
    for phase_key, expected_arg in (
        ("SessionStart", "./hooks/bridge.sh session-start"),
        ("PreInvocation", "./hooks/bridge.sh pre-invocation"),
        ("PreToolUse", "./hooks/bridge.sh pre-tool-use"),
        ("PostToolUse", "./hooks/bridge.sh post-tool-use"),
        ("Stop", "./hooks/bridge.sh stop"),
    ):
        assert expected_arg in json.dumps(hooks_cfg[phase_key])

    skill_text = (PLUGINS_DIR / "skills" / "mcp-coop" / "SKILL.md").read_text(encoding="utf-8")
    desc_match = re.search(r"description:\s*>-\s*\n\s+(.+)", skill_text)
    assert desc_match is not None
    assert len(desc_match.group(1).split()) <= 60
    for required_tool in (
        "coop_get_skill",
        "coop_search_memory",
        "coop_learn_memory",
        "coop_upsert_context_node",
    ):
        assert required_tool in skill_text


@pytest.mark.asyncio
async def test_e2e_pre_invocation_hint_to_mcp_skill_and_memory_isolation() -> None:
    """Сквозной цикл AC-5: PreInvocation hint -> coop_get_skill -> coop_learn_memory -> coop_search_memory."""
    app, _, _ = _build_cloud_app(auth_mode=AuthMode.OAUTH)
    jwt_svc = JWTService(app.state.settings)
    token_a, _ = jwt_svc.issue_access_token(
        auth_context=AuthContext(
            tenant_id="tenant-alpha",
            user_id="user-a",
            client_id="client-a",
            scopes=("mcp:read", "mcp:write", "mcp:admin"),
            auth_mode=AuthMode.OAUTH,
        ),
        issuer="http://test",
        resource="http://test/mcp",
    )
    token_b, _ = jwt_svc.issue_access_token(
        auth_context=AuthContext(
            tenant_id="tenant-beta",
            user_id="user-b",
            client_id="client-b",
            scopes=("mcp:read", "mcp:write", "mcp:admin"),
            auth_mode=AuthMode.OAUTH,
        ),
        issuer="http://test",
        resource="http://test/mcp",
    )
    headers_a = {
        "Authorization": f"Bearer {token_a}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "X-MCP-Coop-Project": "alpha-service",
    }
    headers_b = {
        "Authorization": f"Bearer {token_b}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "X-MCP-Coop-Project": "alpha-service",
    }

    transport = httpx.ASGITransport(app=app)
    async with (
        app.state.mcp_gateway.run_lifespan(),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
            # 1. PreInvocation выдаёт подсказку со ссылкой на coop_get_skill
            pre_resp = await client.post(
                "/api/hooks/pre-invocation",
                headers=headers_a,
                json={
                    "conversationId": "conv-e2e-1",
                    "stack_tags": ["python", "fastapi", "asyncpg"],
                    "prompt": "Configure response_model for new HTTP endpoint",
                },
            )
            assert pre_resp.status_code == 200
            eph_msgs = [
                s["ephemeralMessage"]
                for s in pre_resp.json().get("injectSteps", [])
                if "ephemeralMessage" in s
            ]
            combined_eph = "\n".join(eph_msgs)
            assert "[Available Skill Hint]:" in combined_eph
            assert "coop_get_skill" in combined_eph

            # 2. Вызов MCP coop_get_skill
            skill_rpc = await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_get_skill",
                        "arguments": {"slug": "fastapi"},
                    },
                },
            )
            assert skill_rpc.status_code == 200
            skill_res = skill_rpc.json()["result"]["structuredContent"]
            assert skill_res["found"] is True

            # 3. Вызов MCP coop_learn_memory для tenant-alpha
            learn_rpc = await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_learn_memory",
                        "arguments": {
                            "title": "Asyncpg pool timeout fix",
                            "error_symptom": "PoolAcquireTimeout in FastAPI endpoint",
                            "solution": "Release connection before external HTTP calls.",
                            "stack_tags": ["python", "fastapi", "asyncpg"],
                            "project_id": "alpha-service",
                        },
                    },
                },
            )
            assert learn_rpc.status_code == 200
            assert learn_rpc.json()["result"]["structuredContent"]["stored"] is True

            # 4. tenant-alpha находит сохранённый урок
            search_a = await client.post(
                "/mcp",
                headers=headers_a,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_search_memory",
                        "arguments": {
                            "query": "PoolAcquireTimeout FastAPI",
                            "stack_tags": ["python", "fastapi"],
                            "project_id": "alpha-service",
                        },
                    },
                },
            )
            assert search_a.status_code == 200
            res_a = search_a.json()["result"]["structuredContent"]
            assert res_a["count"] == 1
            assert res_a["results"][0]["title"] == "Asyncpg pool timeout fix"

            # 5. tenant-beta НЕ видит урок tenant-alpha
            search_b = await client.post(
                "/mcp",
                headers=headers_b,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "coop_search_memory",
                        "arguments": {
                            "query": "PoolAcquireTimeout FastAPI",
                            "stack_tags": ["python", "fastapi"],
                            "project_id": "alpha-service",
                        },
                    },
                },
            )
            assert search_b.status_code == 200
            res_b = search_b.json()["result"]["structuredContent"]
            assert res_b["count"] == 0


def test_bridge_script_rejects_invalid_phase_fail_open() -> None:
    """Проверяет, что `bridge.sh` отклоняет недопустимое имя фазы (path traversal) fail-open без сети."""
    proc_invalid = subprocess.run(
        ["./hooks/bridge.sh", "../../oauth/token"],
        cwd=PLUGINS_DIR,
        input="{}",
        text=True,
        capture_output=True,
        env={**os.environ, "MCP_COOP_URL": "http://127.0.0.1:59999"},
        timeout=3,
        check=False,
    )
    assert proc_invalid.returncode == 0
    assert proc_invalid.stdout.strip() == "{}"


@pytest.mark.asyncio
async def test_security_edge_cases_guardrails_sanitization_and_health() -> None:
    """Проверяет security edge cases: Windows-пути, пустой OVERWRITE, глубокую санитизацию и /health."""
    app, fake_db, _ = _build_cloud_app(auth_mode=AuthMode.DEV)
    fake_db.pool.harness_components["broken-overwrite-guard"] = {
        "id": str(uuid.uuid4()),
        "slug": "broken-overwrite-guard",
        "component_type": ComponentType.GUARDRAIL.value,
        "scope": "global",
        "stack_tags": ["global"],
        "title": "Empty Overwrite Guard",
        "description": "Overwrite without replacement should be ignored.",
        "content": "noop",
        "metadata": {
            "matcher": "run_command",
            "pattern": "echo hello",
            "action": "overwrite",
        },
        "status": ComponentStatus.COMPOSED.value,
        "score": 1.0,
        "usage_count": 0,
        "version": 1,
        "tenant_id": "acme",
    }

    acme_headers = {
        "X-Tenant-ID": "acme",
        "X-MCP-Coop-Project": "sec-proj",
        "X-MCP-Coop-Client": "thin-plugin",
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp_win = await client.post(
            "/api/hooks/pre-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-sec",
                "toolName": "write_file",
                "toolArgs": {
                    "Path": r"C:\app\.env.production",
                    "items": [{"api_key": "secret-in-list"}],
                },
            },
        )
        assert resp_win.status_code == 200
        assert resp_win.json()["decision"] == "ask"
        win_tel = json.loads(fake_db.pool.hook_events[-1][5])["_telemetry"]
        assert "cloud-sensitive-path-guard" in win_tel["tool_metrics"]["guardrail_hits"]
        assert win_tel["tool_metrics"]["risk_level"] == "high"
        win_payload = json.loads(fake_db.pool.hook_events[-1][4])
        assert win_payload["toolArgs"]["items"][0]["api_key"] == "***REDACTED***"

        resp_ow = await client.post(
            "/api/hooks/pre-tool-use",
            headers=acme_headers,
            json={
                "conversationId": "conv-sec",
                "toolName": "run_command",
                "toolArgs": {"CommandLine": "echo hello"},
            },
        )
        assert resp_ow.status_code == 200
        assert resp_ow.json()["decision"] == "allow"

        # 3. GET /health возвращает auth_mode и mcp_protocol без утечки секретов
        resp_health = await client.get("/health")
        assert resp_health.status_code == 200
        health_data = resp_health.json()
        assert health_data["auth_mode"] == "dev"
        assert health_data["mcp_protocol"] == "2026-07-28"
        assert "jwt_secret" not in json.dumps(health_data)
