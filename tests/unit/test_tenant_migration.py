"""Unit-тесты Zero-Data-Loss миграции PostgreSQL 18 и конфигурации Auth/Multi-Tenancy (План 1)."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Any, Self

import pytest

from src.core.config import DEFAULT_JWT_SECRET, CoreSettings
from src.core.db.postgres import SCHEMA_DDL, PostgresDatabase
from src.core.enums import AuthMode, MCPTaskStatus, MCPToolName, OAuthTokenType


class _FakeTransaction:
    """Минимальный async context manager транзакции asyncpg."""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def __aenter__(self) -> Self:
        self._events.append("tx_enter")
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._events.append("tx_exit")


class _FakeConn:
    """Фейковое соединение asyncpg для проверки транзакционного исполнения SCHEMA_DDL."""

    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.events: list[str] = []

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self.events)

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed_sql.append(sql)
        self.events.append("execute")
        return "OK"


class _FakePool:
    """Фейковый пул соединений asyncpg для оффлайн-проверки PostgresDatabase.init_schema()."""

    def __init__(self) -> None:
        self.conn = _FakeConn()

    @asynccontextmanager
    async def acquire(self) -> Any:
        yield self.conn


def test_schema_ddl_contains_all_ten_tables() -> None:
    """Проверяет наличие всех 7 legacy-таблиц и 3 новых OAuth/Task таблиц в SCHEMA_DDL."""
    expected_tables = (
        "projects",
        "harness_components",
        "memories",
        "hook_events",
        "decision_providers",
        "session_compactions",
        "project_context_nodes",
        "oauth_clients",
        "oauth_tokens",
        "mcp_tasks",
    )
    for table_name in expected_tables:
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in SCHEMA_DDL, (
            f"Missing CREATE TABLE IF NOT EXISTS {table_name} in SCHEMA_DDL"
        )


def test_schema_ddl_preserves_project_context_nodes_uuid_fk() -> None:
    """Критическая проверка: `project_context_nodes.project_id` остаётся UUID FK, а не TEXT."""
    match = re.search(
        r"CREATE TABLE IF NOT EXISTS project_context_nodes\s*\((.*?)\);",
        SCHEMA_DDL,
        flags=re.DOTALL,
    )
    assert match is not None
    table_body = match.group(1)

    assert "project_id UUID REFERENCES projects(id) ON DELETE CASCADE" in table_body
    assert "project_id TEXT" not in table_body
    assert "tenant_id TEXT NOT NULL DEFAULT 'default'" in table_body
    assert "project_slug TEXT NOT NULL DEFAULT ''" in table_body
    assert "ALTER TABLE project_context_nodes ALTER COLUMN workspace_path DROP NOT NULL;" in SCHEMA_DDL
    assert "ALTER TABLE project_context_nodes ALTER COLUMN workspace_path SET DEFAULT '';" in SCHEMA_DDL


def test_schema_ddl_preserves_backward_compatible_on_conflict_keys() -> None:
    """Проверяет сохранность всех существующих UNIQUE ограничений под текущие ON CONFLICT запросы."""
    assert "workspace_path TEXT UNIQUE" in SCHEMA_DDL
    assert "slug TEXT UNIQUE NOT NULL" in SCHEMA_DDL
    assert "name TEXT UNIQUE NOT NULL" in SCHEMA_DDL
    assert "UNIQUE (conversation_id, checkpoint_hash)" in SCHEMA_DDL
    assert "UNIQUE (workspace_path, relative_path)" in SCHEMA_DDL


def test_schema_ddl_zero_data_loss_migrations_and_backfills() -> None:
    """Проверяет добавление tenant_id/project_id, backfill-блоки и partial unique индексы."""
    for table_name in (
        "projects",
        "harness_components",
        "memories",
        "hook_events",
        "decision_providers",
        "session_compactions",
        "project_context_nodes",
    ):
        assert f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';" in SCHEMA_DDL

    assert "ALTER TABLE projects ADD COLUMN IF NOT EXISTS project_slug TEXT NOT NULL DEFAULT '';" in SCHEMA_DDL
    assert "table_schema = current_schema()" in SCHEMA_DDL
    assert "ALTER TABLE projects ALTER COLUMN workspace_path DROP NOT NULL;" in SCHEMA_DDL
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_tenant_slug" in SCHEMA_DDL
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_context_nodes_tenant_project_node" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_components_tenant_slug" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_memories_tenant_project" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_hook_events_tenant_project_created" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_decision_providers_tenant_name" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_compactions_tenant_project_created" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client_user" in SCHEMA_DDL
    assert "CREATE INDEX IF NOT EXISTS idx_mcp_tasks_tenant_status" in SCHEMA_DDL
    assert "UPDATE memories m" in SCHEMA_DDL
    assert "UPDATE project_context_nodes n" in SCHEMA_DDL
    assert "UPDATE projects p" in SCHEMA_DDL

    # Инвариант Плана 1: MCPToolName остаётся ровно на 8 инструментах до Плана 2
    assert len(MCPToolName) == 8


@pytest.mark.asyncio
async def test_postgres_init_schema_runs_in_single_transaction_and_is_idempotent() -> None:
    """Проверяет транзакционный запуск SCHEMA_DDL и идемпотентность повторного init_schema()."""
    db = PostgresDatabase("postgresql://user:pass@localhost:5432/db")
    fake_pool = _FakePool()
    db._pool = fake_pool  # type: ignore[assignment]

    await db.init_schema()
    await db.init_schema()

    assert fake_pool.conn.events == [
        "tx_enter",
        "execute",
        "tx_exit",
        "tx_enter",
        "execute",
        "tx_exit",
    ]
    assert len(fake_pool.conn.executed_sql) == 2
    assert fake_pool.conn.executed_sql[0] == SCHEMA_DDL


def test_auth_enums_and_core_settings_validation() -> None:
    """Проверяет доменные enum'ы и защиту от небезопасного секрета в AUTH_MODE=oauth."""
    assert AuthMode.DEV == "dev"
    assert AuthMode.OAUTH == "oauth"
    assert OAuthTokenType.AUTH_CODE == "auth_code"
    assert OAuthTokenType.REFRESH == "refresh"
    assert set(MCPTaskStatus) == {"pending", "running", "completed", "failed", "cancelled"}

    dev_settings = CoreSettings()
    assert dev_settings.auth_mode == AuthMode.DEV
    assert dev_settings.has_insecure_oauth_secret is False
    dev_settings.ensure_oauth_secret_valid()

    insecure_oauth = CoreSettings(auth_mode=AuthMode.OAUTH, jwt_secret=DEFAULT_JWT_SECRET)
    assert insecure_oauth.has_insecure_oauth_secret is True
    with pytest.raises(ValueError, match="MCP_COOP_JWT_SECRET"):
        insecure_oauth.ensure_oauth_secret_valid()

    short_oauth = CoreSettings(auth_mode=AuthMode.OAUTH, jwt_secret="too-short-secret")
    assert short_oauth.has_insecure_oauth_secret is True

    valid_oauth = CoreSettings(
        auth_mode=AuthMode.OAUTH,
        jwt_secret="super-strong-production-secret-at-least-32-chars",
        oauth_allowed_scopes="mcp:read, mcp:write mcp:read",
    )
    assert valid_oauth.has_insecure_oauth_secret is False
    valid_oauth.ensure_oauth_secret_valid()
    assert valid_oauth.oauth_scopes_tuple == ("mcp:read", "mcp:write")
