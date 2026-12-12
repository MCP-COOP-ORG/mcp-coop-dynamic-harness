"""Асинхронный слой доступа к PostgreSQL 18 + pgvector + pg_trgm (Layer 2: Storage Engine).

Отвечает за управление нативным пулом соединений asyncpg, идемпотентную инициализацию
DDL-схемы (проекты, компоненты Harness, гибридная векторно-полнотекстовая память, аудит хуков,
рантайм-реестр провайдеров Tier 2 и архив сводок сжатия контекста SPEC-003) и диагностику БД.
"""

from __future__ import annotations

import logging

import asyncpg

from src.core.enums import ComponentStatus, ScopeType

logger = logging.getLogger("mcp_coop.core.db.postgres")

# Идемпотентная DDL-схема хранилища по спецификации Раздела 4.1 SPEC.md и Phase 0 Cloud Migration.
# Выполняется внутри единой транзакции на старте ядра, что гарантирует атомарное
# развёртывание расширений (vector, pg_trgm), миграцию legacy-таблиц без потери данных (Zero-Data-Loss),
# создание новых OAuth/Task таблиц и GIN/HNSW-индексов без внешних миграторов.
SCHEMA_DDL: str = f"""
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. Зарегистрированные локальные и облачные проекты
CREATE TABLE IF NOT EXISTS projects (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_path TEXT UNIQUE,
    name TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    stack_tags TEXT[] NOT NULL DEFAULT ARRAY['{ScopeType.GLOBAL}'],
    profile_overrides JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    project_slug TEXT NOT NULL DEFAULT '',
    last_synced_at TIMESTAMPTZ DEFAULT NOW(),
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS profile_overrides JSONB NOT NULL DEFAULT '{{}}'::jsonb;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE projects ADD COLUMN IF NOT EXISTS project_slug TEXT NOT NULL DEFAULT '';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'projects'
          AND column_name = 'workspace_path'
          AND is_nullable = 'NO'
    ) THEN
        ALTER TABLE projects ALTER COLUMN workspace_path DROP NOT NULL;
    END IF;

    WITH candidates AS (
        SELECT
            p.id,
            p.tenant_id,
            p.created_at,
            coalesce(
                nullif(
                    trim(
                        both '-' FROM regexp_replace(
                            lower(
                                coalesce(
                                    nullif(p.name, ''),
                                    nullif(regexp_replace(rtrim(coalesce(p.workspace_path, ''), '/'), '^.*/', ''), ''),
                                    left(p.id::text, 8)
                                )
                            ),
                            '[^a-z0-9_-]+',
                            '-',
                            'g'
                        )
                    ),
                    ''
                ),
                left(p.id::text, 8)
            ) AS base_slug
        FROM projects p
        WHERE p.project_slug = ''
    ),
    ranked AS (
        SELECT
            c.id,
            c.tenant_id,
            c.base_slug,
            ROW_NUMBER() OVER (
                PARTITION BY c.tenant_id, c.base_slug
                ORDER BY c.created_at NULLS LAST, c.id
            ) AS rn,
            EXISTS (
                SELECT 1
                FROM projects existing
                WHERE existing.tenant_id = c.tenant_id
                  AND existing.project_slug = c.base_slug
                  AND existing.id <> c.id
            ) AS already_taken
        FROM candidates c
    )
    UPDATE projects p
    SET project_slug = CASE
        WHEN r.rn > 1 OR r.already_taken THEN r.base_slug || '-' || left(p.id::text, 6)
        ELSE r.base_slug
    END
    FROM ranked r
    WHERE p.id = r.id;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_tenant_slug
    ON projects (tenant_id, project_slug)
    WHERE project_slug <> '';
CREATE INDEX IF NOT EXISTS idx_projects_tenant_synced
    ON projects (tenant_id, last_synced_at DESC);

-- 2. Компоненты харнеса (Harness: System Prompt, Guardrails, Skills, Tool Guidance, Scripts, Subagents)
CREATE TABLE IF NOT EXISTS harness_components (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug TEXT UNIQUE NOT NULL,
    component_type TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '{ScopeType.GLOBAL}',
    stack_tags TEXT[] NOT NULL DEFAULT ARRAY['{ScopeType.GLOBAL}'],
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    embedding vector(768),
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(slug, '') || ' ' || coalesce(title, '') || ' ' || coalesce(description, ''))
    ) STORED,
    status TEXT NOT NULL DEFAULT '{ComponentStatus.COMPOSED}',
    score REAL NOT NULL DEFAULT 1.0,
    usage_count INT NOT NULL DEFAULT 0,
    source_project_path TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    version INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE harness_components ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE harness_components ADD COLUMN IF NOT EXISTS content_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE harness_components ADD COLUMN IF NOT EXISTS embedding vector(768);
ALTER TABLE harness_components ADD COLUMN IF NOT EXISTS search_tsv tsvector GENERATED ALWAYS AS (
    to_tsvector('simple', coalesce(slug, '') || ' ' || coalesce(title, '') || ' ' || coalesce(description, ''))
) STORED;

CREATE INDEX IF NOT EXISTS idx_components_tenant_slug ON harness_components (tenant_id, slug);
CREATE INDEX IF NOT EXISTS idx_components_tsv ON harness_components USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_components_desc_trgm ON harness_components USING GIN (description gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_components_embedding_hnsw ON harness_components USING hnsw (embedding vector_cosine_ops) WHERE embedding IS NOT NULL;

-- 3. Сквозная база опыта и решений ошибок (Memory компонент из Harness)
CREATE TABLE IF NOT EXISTS memories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL,
    error_symptom TEXT NOT NULL,
    solution TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '{ScopeType.GLOBAL}',
    stack_tags TEXT[] NOT NULL DEFAULT ARRAY['{ScopeType.GLOBAL}'],
    embedding vector(768),
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(error_symptom, '') || ' ' || coalesce(solution, ''))
    ) STORED,
    helpful_count INT NOT NULL DEFAULT 0,
    source_project_path TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE memories ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE memories ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT '';

DO $$
BEGIN
    UPDATE memories m
    SET
        project_id = coalesce(nullif(p.project_slug, ''), p.id::text),
        tenant_id = CASE WHEN m.tenant_id = 'default' THEN p.tenant_id ELSE m.tenant_id END
    FROM projects p
    WHERE m.project_id = ''
      AND m.source_project_path IS NOT NULL
      AND m.source_project_path <> ''
      AND p.workspace_path = m.source_project_path;
END $$;

CREATE INDEX IF NOT EXISTS idx_memories_tenant_project ON memories (tenant_id, project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_tsv ON memories USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_memories_symptom_trgm ON memories USING GIN (error_symptom gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_memories_embedding_hnsw ON memories USING hnsw (embedding vector_cosine_ops) WHERE embedding IS NOT NULL;

-- 4. Лог перехватов и событий жизненных хуков
CREATE TABLE IF NOT EXISTS hook_events (
    id BIGSERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    workspace_path TEXT,
    event_type TEXT NOT NULL,
    tool_name TEXT,
    payload JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    decision JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE hook_events ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE hook_events ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_hook_events_tenant_project_created ON hook_events (tenant_id, project_id, created_at DESC);

-- 5. Рантайм-реестр провайдеров второго контура принятия решений (Tier 2 Decision API Pool)
CREATE TABLE IF NOT EXISTS decision_providers (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT UNIQUE NOT NULL,
    dialect TEXT NOT NULL,
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key TEXT NOT NULL DEFAULT '',
    priority INT NOT NULL DEFAULT 100,
    timeout_ms INT NOT NULL DEFAULT 600,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    created_at TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE decision_providers ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
CREATE INDEX IF NOT EXISTS idx_decision_providers_tenant_name ON decision_providers (tenant_id, name);

-- 6. Долгосрочный архив сводок сжатия контекста (<summary> после /compact, SPEC-003)
CREATE TABLE IF NOT EXISTS session_compactions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id TEXT NOT NULL,
    workspace_path TEXT,
    agent_type TEXT NOT NULL,
    step_idx INT NOT NULL DEFAULT 0,
    checkpoint_hash TEXT NOT NULL,
    summary_text TEXT NOT NULL,
    stack_tags TEXT[] NOT NULL DEFAULT ARRAY['{ScopeType.GLOBAL}'],
    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    embedding vector(768),
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(summary_text, '') || ' ' || coalesce(workspace_path, ''))
    ) STORED,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    project_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (conversation_id, checkpoint_hash)
);
ALTER TABLE session_compactions ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE session_compactions ADD COLUMN IF NOT EXISTS project_id TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_compactions_tenant_project_created
    ON session_compactions (tenant_id, project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_compactions_workspace_created
    ON session_compactions (workspace_path, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_compactions_tsv
    ON session_compactions USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_compactions_summary_trgm
    ON session_compactions USING GIN (summary_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_compactions_embedding_hnsw
    ON session_compactions USING hnsw (embedding vector_cosine_ops)
    WHERE embedding IS NOT NULL;

-- 7. Версионированные узлы графа .context/ для 3-Way Hash Sync (SPEC-002)
CREATE TABLE IF NOT EXISTS project_context_nodes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id UUID REFERENCES projects(id) ON DELETE CASCADE,
    workspace_path TEXT DEFAULT '',
    relative_path TEXT NOT NULL,
    node_id TEXT NOT NULL,
    entity_class TEXT NOT NULL DEFAULT 'Module',
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    base_hash TEXT NOT NULL DEFAULT '',
    file_updated_at TIMESTAMPTZ DEFAULT NOW(),
    embedding vector(768),
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(node_id, '') || ' ' || coalesce(content, ''))
    ) STORED,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    project_slug TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (workspace_path, relative_path)
);
ALTER TABLE project_context_nodes ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default';
ALTER TABLE project_context_nodes ADD COLUMN IF NOT EXISTS project_slug TEXT NOT NULL DEFAULT '';
ALTER TABLE project_context_nodes ALTER COLUMN workspace_path DROP NOT NULL;
ALTER TABLE project_context_nodes ALTER COLUMN workspace_path SET DEFAULT '';

DO $$
BEGIN
    UPDATE project_context_nodes n
    SET
        project_slug = coalesce(nullif(p.project_slug, ''), p.id::text),
        tenant_id = p.tenant_id
    FROM projects p
    WHERE n.project_slug = ''
      AND (
          (n.project_id IS NOT NULL AND p.id = n.project_id)
          OR (n.workspace_path IS NOT NULL AND n.workspace_path <> '' AND p.workspace_path = n.workspace_path)
      );
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_context_nodes_tenant_project_node
    ON project_context_nodes (tenant_id, project_slug, node_id)
    WHERE project_slug <> '';
CREATE INDEX IF NOT EXISTS idx_context_nodes_tenant_project
    ON project_context_nodes (tenant_id, project_slug, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_context_nodes_tsv ON project_context_nodes USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_context_nodes_content_trgm ON project_context_nodes USING GIN (content gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_context_nodes_embedding_hnsw ON project_context_nodes USING hnsw (embedding vector_cosine_ops) WHERE embedding IS NOT NULL;

-- 8. Зарегистрированные OAuth 2.1 клиенты (RFC 7591 Dynamic Client Registration)
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL DEFAULT '',
    client_secret_hash TEXT NOT NULL DEFAULT '',
    redirect_uris TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
    grant_types TEXT[] NOT NULL DEFAULT ARRAY['authorization_code', 'refresh_token'],
    response_types TEXT[] NOT NULL DEFAULT ARRAY['code'],
    token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none',
    scopes TEXT[] NOT NULL DEFAULT ARRAY['mcp:read', 'mcp:write'],
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. Одноразовые коды авторизации и ротируемые refresh-токены (в БД хранятся только SHA-256 хэши)
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    token_type TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    user_id TEXT NOT NULL,
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    code_challenge TEXT NOT NULL DEFAULT '',
    redirect_uri TEXT NOT NULL DEFAULT '',
    resource TEXT NOT NULL DEFAULT '',
    scopes TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client_user ON oauth_tokens (client_id, user_id, token_type);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_expires ON oauth_tokens (expires_at);

-- 10. Персистентное состояние асинхронных MCP Tasks (длительные операции в cloud-режиме)
CREATE TABLE IF NOT EXISTS mcp_tasks (
    task_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    status_message TEXT NOT NULL DEFAULT '',
    progress REAL NOT NULL DEFAULT 0.0,
    result_json JSONB,
    error_text TEXT NOT NULL DEFAULT '',
    ttl_ms INT NOT NULL DEFAULT 300000,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_mcp_tasks_tenant_status ON mcp_tasks (tenant_id, status, created_at DESC);
"""


def normalize_asyncpg_dsn(dsn: str) -> str:
    """Нормализует DSN-строку подключения для прямой передачи в asyncpg.create_pool().

    Почему это важно:
    - В окружении Docker часто задаётся переменная DATABASE_URL в формате SQLAlchemy
      (`postgresql+asyncpg://...` или `postgres+asyncpg://...`).
    - Нативный драйвер asyncpg принимает только схемы `postgresql://` или `postgres://`,
      поэтому нормализация защищает от падения на старте при любом варианте конфигурации.
    """
    normalized = dsn.strip()
    if normalized.startswith("postgresql+asyncpg://"):
        return "postgresql://" + normalized.removeprefix("postgresql+asyncpg://")
    if normalized.startswith("postgres+asyncpg://"):
        return "postgresql://" + normalized.removeprefix("postgres+asyncpg://")
    return normalized


class PostgresDatabase:
    """Менеджер асинхронного пула соединений PostgreSQL и инициализатор схемы БД.

    Почему выбран нативный asyncpg.Pool вместо SQLAlchemy ORM:
    - Минимальный оверхед по памяти и латентности при обработке синхронных хуков PreToolUse (<5 мс).
    - Прямая работа с типами PostgreSQL (массивы TEXT[], JSONB, tsvector и vector(768))
      без промежуточной сериализации тяжёлых моделей ORM.
    """

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        command_timeout: float = 30.0,
    ) -> None:
        self._dsn: str = normalize_asyncpg_dsn(dsn)
        self._min_size: int = min_size
        self._max_size: int = max_size
        self._command_timeout: float = command_timeout
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        """Возвращает активный пул соединений или выбрасывает RuntimeError, если пул не инициализирован."""
        if self._pool is None:
            raise RuntimeError("PostgreSQL connection pool is not initialized")
        return self._pool

    @property
    def is_connected(self) -> bool:
        """Проверяет, инициализирован ли пул соединений в текущем жизненном цикле."""
        return self._pool is not None

    async def connect(self) -> None:
        """Создаёт пул соединений asyncpg и гарантированно накатывает идемпотентную схему БД."""
        if self._pool is not None:
            return

        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            command_timeout=self._command_timeout,
        )
        await self.init_schema()
        logger.info("PostgreSQL connection pool initialized and schema verified")

    async def init_schema(self) -> None:
        """Атомарно создаёт расширения pgvector/pg_trgm, таблицы и индексы внутри транзакции."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(SCHEMA_DDL)

    async def check_health(self) -> bool:
        """Выполняет быстрый легковесный пинг БД (`SELECT 1`) для эндпоинта /health."""
        if self._pool is None:
            return False
        try:
            val = await self._pool.fetchval("SELECT 1")
            return bool(val == 1)
        except Exception as exc:  # noqa: BLE001
            logger.debug("PostgreSQL health check failed: %s", exc)
            return False

    async def close(self) -> None:
        """Корректно закрывает все соединения пула при остановке ASGI-сервера."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("PostgreSQL connection pool closed")
