# ⚡ mcp-coop-dynamic-harness

[![CI](https://github.com/MCP-COOP-ORG/mcp-coop-dynamic-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/MCP-COOP-ORG/mcp-coop-dynamic-harness/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-3776AB.svg)](https://www.python.org/downloads/)
[![MCP 2+](https://img.shields.io/badge/MCP-2026--07--28-emerald.svg)](https://modelcontextprotocol.io/)

**Language:** English | [Русский](./README.ru.md)

**MCP-COOP Dynamic Harness** is a cloud-native dynamic context, cross-project hybrid memory, and lifecycle hooks platform for AI coding agents (**Google Antigravity**, **Claude Code**, **Cursor**, **OpenAI Codex CLI**, **OpenCode CLI**) built on native **MCP 2+ (`2026-07-28`)** and **OAuth 2.1**.

It connects via a single ultra-thin global plugin (`plugins/mcp-coop/` — no local CLI, no `rules/AGENTS.md` injected into repositories, and zero local filesystem access on the server), persists tenant- and project-isolated knowledge in **PostgreSQL 18 (`pgvector`) + Redis 7** inside Docker, and exposes **10 Cloud Tools**, **4 Resources**, **3 Prompts**, **Tasks**, **Elicitation**, **MCP Apps**, and a **5-phase Lifecycle Hooks bus**.

---

## 🧠 Architecture (Cloud-Native MCP 2+ & Global Thin Plugin)

```mermaid
flowchart LR
    subgraph Client["Client Layer (Antigravity / Claude Code / Cursor)"]
        Plugin["Global Thin Plugin plugins/mcp-coop/\n(plugin.json + mcp_config.json [harness]\n+ hooks.json + skills/mcp-coop/SKILL.md)"]
        Bridge["hooks/bridge.sh\n(POSIX sh, fail-open, <=3s)"]
        Plugin --> Bridge
    end

    subgraph Core["Docker Core mcp-coop-dynamic-harness-core (127.0.0.1:8787)"]
        Auth["Auth & OAuth 2.1\n(RFC 9728 / 8414 / 7591, PKCE S256, AuthContext)"]
        MCP["Native MCPServer (/mcp, 2026-07-28)\n10 Tools | 4 Resources | 3 Prompts | Tasks | Elicitation | MCP Apps"]
        Hooks["Lifecycle Hooks Bus (/api/hooks/*)\nSessionStart | PreInvocation | PreToolUse | PostToolUse | Stop"]
        Engine["Domain Services\nDynamic RAG | DecisionEngine | ContextGraph | Maintenance | Visualizer"]

        Auth --> MCP
        Auth --> Hooks
        MCP --> Engine
        Hooks --> Engine
    end

    subgraph Storage["Isolated Knowledge Storage"]
        PG[("PostgreSQL 18 + pgvector\nmcp_coop_dynamic_harness\n(10 tables, tenant_id + project_id)")]
        Redis[("Redis 7 Alpine\n(sessions, counters, LangCache, task state)")]
    end

    Plugin -- "Streamable HTTP (Bearer)" --> Auth
    Bridge -- "HTTP POST (Bearer, fail-open)" --> Auth
    Engine --> PG
    Engine --> Redis
```

### Core Design Principles
1. **Global Thin Plugin (`plugins/mcp-coop/`):** installed globally once and serves every repository without polluting target repos. Contains only `plugin.json`, `mcp_config.json` (server key `"harness"`), `hooks.json`, `hooks/bridge.sh`, and a compact trigger `skills/mcp-coop/SKILL.md`.
2. **MCP Tool Name Length Budget:** combining plugin `mcp-coop` and server key `"harness"` keeps the longest fully-qualified tool name (`mcp_mcp-coop_harness_coop_manage_decision_providers`) at **51 characters** (safely under Cursor's 60-char and OpenAI/Anthropic/Gemini's 64-char limits).
3. **3-Layer Instruction Delivery (no `rules/AGENTS.md`):** `MCPServer(instructions=...)` + compact `SKILL.md` + targeted hints from cloud hooks (`PreInvocation`, `PostToolUse`, `Stop`).
4. **Zero Local FS:** the core server never reads or writes the developer's local filesystem — context graphs (`project_context_nodes`), episodic memories (`memories`), `/compact` summaries (`session_compactions`), and harness components (`harness_components`) live in PostgreSQL isolated by `(tenant_id, project_id)`.

---

## ⚡ Quick Start

### 1. Configure Environment (Optional)
Copy the template if you want to enable embeddings (`GEMINI_API_KEY` / `EMBEDDING_API_KEY`) or cloud OAuth 2.1 (`AUTH_MODE=oauth`):

```bash
cp .env.example .env
```

### 2. Start the Docker Stack
Launch all 3 services (`mcp-coop-dynamic-harness-core`, `mcp-coop-dynamic-harness-postgres`, `mcp-coop-dynamic-harness-redis`):

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

Verify health:
```bash
curl -s http://127.0.0.1:8787/health
# -> {"status": "ok", "service": "mcp-coop-dynamic-harness-core", "mcp_protocol": "2026-07-28", ...}
```

### 3. Connect the Global Plugin (`plugins/mcp-coop/`)
Copy or symlink [`plugins/mcp-coop/`](./plugins/mcp-coop/) into your agent's global plugins directory (for example `~/.gemini/config/plugins/mcp-coop/` for Antigravity) and ensure `plugins/mcp-coop/hooks/bridge.sh` is executable (`chmod +x`).

Optional environment variables for `hooks/bridge.sh`:
* `MCP_COOP_URL` — core base URL (default: `http://127.0.0.1:8787`).
* `MCP_COOP_TOKEN` — Bearer token for cloud `AUTH_MODE=oauth`.
* `MCP_COOP_PROJECT_ID` — explicit logical project slug (otherwise derived server-side from payload).

---

## 🔐 Authentication (`AUTH_MODE=dev` vs `AUTH_MODE=oauth`)

| Mode | Use Case | Middleware & Endpoint Behavior |
| :--- | :--- | :--- |
| **`AUTH_MODE=dev`** *(local default)* | Local Docker on `127.0.0.1:8787` | Allows unauthenticated requests as `AuthContext(tenant_id="default", user_id="local-dev")`; supports `X-Tenant-ID` for local multi-tenant testing. |
| **`AUTH_MODE=oauth`** *(cloud production)* | Public HTTPS instance behind reverse proxy | Requires valid JWT `Authorization: Bearer <token>` on `/mcp` and `/api/hooks/*`; returns `401` + `WWW-Authenticate: Bearer resource_metadata="..."` when missing/invalid. Enforces strong `JWT_SECRET` (≥32 bytes) and `PUBLIC_BASE_URL`. |

**Implemented OAuth 2.1 Standards:**
* `GET /.well-known/oauth-protected-resource` & `/.well-known/oauth-protected-resource/mcp` (RFC 9728).
* `GET /.well-known/oauth-authorization-server` (RFC 8414).
* `POST /oauth/register` — Dynamic Client Registration (RFC 7591).
* `GET/POST /oauth/authorize` — Authorization Code with mandatory PKCE `S256`.
* `POST /oauth/token` — `authorization_code` and rotating `refresh_token` exchange for JWT (`HS256`).

---

## 🛠️ Native MCP 2+ Capabilities (`/mcp`, Stateless Streamable HTTP)

### 10 Cloud Tools
| Tool | Scope | Purpose |
| :--- | :--- | :--- |
| `coop_get_factory_status` | `mcp:read` | Core health, DB/Redis status, auth mode, and MCP protocol version *(name preserved for contract compatibility)*. |
| `coop_query_context_graph` | `mcp:read` | Semantic + FTS search across `project_context_nodes` and DAG dependency traversal in PostgreSQL. |
| `coop_search_memory` | `mcp:read` | Hybrid search (`pgvector` + `tsvector` + `pg_trgm` RRF) over cross-project episodic memories and `/compact` history. |
| `coop_learn_memory` | `mcp:write` | Persist resolved bugs, architectural patterns, or lessons with automatic embedding generation. |
| `coop_get_skill` | `mcp:read` | Fetch full instructions for a dynamic harness skill/rule by `slug` (supports `coop_skill_hint` from `PreInvocation`). |
| `coop_propose_harness_edit` | `mcp:write` | Propose a draft harness rule/skill (supports two-round MCP 2+ `Elicitation` confirmation). |
| `coop_publish_skill` | `mcp:write` | Publish/update a skill or rule directly in the tenant's PostgreSQL harness catalog. |
| `coop_upsert_context_node` | `mcp:write` | Upsert a node in the cloud context graph (`project_context_nodes`) with frontmatter validation. |
| `coop_manage_decision_providers` | `mcp:admin` | Inspect/manage Tier 2 Decisions API providers (requires `mcp:admin` in OAuth mode). |
| `coop_run_maintenance` | `mcp:admin` | Trigger background memory distillation, stale log cleanup, and health maintenance (supports MCP 2+ `Tasks`). |

### 4 Resources, 3 Prompts & MCP 2+ Extensions
* **Resources:** `coop://factory/status`, `coop://skills/{slug}`, `coop://projects/{project_id}/context-graph`, `coop://projects/{project_id}/memories/recent`.
* **Prompts:** `coop_architect_plan`, `coop_debug_incident`, `coop_review_changes`.
* **Extensions:**
  * **Tasks (`tasks/get`, `tasks/result`, `tasks/cancel`, `tasks/list`)** — async background execution with PostgreSQL (`mcp_tasks`) and Redis tracking.
  * **Elicitation (`2026-07-28` + `2025-11-25`)** — interactive confirmation for destructive or draft-creating tool calls.
  * **MCP Apps (`ui://mcp-coop/memory-explorer`, `ui://mcp-coop/context-graph`, `ui://mcp-coop/maintenance-report`)** — self-contained HTML/CSS/JS widgets with zero external CDN dependencies.

---

## 🪝 5-Phase Cloud Lifecycle Hooks (`/api/hooks/*`)

All 5 phases route through a single 19-line POSIX fail-open bridge (`plugins/mcp-coop/hooks/bridge.sh`):
1. `POST /api/hooks/session-start` — session registration, project context resolution, and recent `/compact` summary injection.
2. `POST /api/hooks/pre-invocation` — deterministic SEO + semantic routing of up to 2 harness skill hints (`[Available Skill Hint]: <slug>`).
3. `POST /api/hooks/pre-tool-use` — deterministic Tier 1 guardrails against dangerous shell commands (`rm -rf /`, `git push --force`, secret file reads) and explicit fail-open `allow` when core is unreachable.
4. `POST /api/hooks/post-tool-use` — failure tracking, loop detection, and Error Recovery RAG hints.
5. `POST /api/hooks/stop` — session summary, `/compact` compaction persistence, and background learning triggers.

---

## 🧪 Development & Verification

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Full test suite (60 tests, including 44-case golden skills routing eval)
.venv/bin/pytest -q

# Linting & static type checking
.venv/bin/ruff check src/core/ tests/
.venv/bin/pyright src/core/

# Validate local .context/ DAG
.venv/bin/python -c "from pathlib import Path; from src.core.graph import ContextGraphService; r = ContextGraphService(Path.cwd()).validate(); assert r.is_valid, r; print(r)"

# Verify global thin plugin parity
diff -rq plugins/mcp-coop .agents/plugins/mcp-coop
```

---

## 📚 Specifications, Contributing & Security

* [**`specs/006-cloud-native-mcp2-platform.md`**](./specs/006-cloud-native-mcp2-platform.md) — Current Cloud-Native MCP 2+ Platform SDD.
* [**`specs/005-smart-tag-routing-pre-invocation.md`**](./specs/005-smart-tag-routing-pre-invocation.md) — SEO & semantic tag routing specification.
* [**`.context/index.md`**](./.context/index.md) — Machine-verifiable Context Graph (22 nodes, 112 edges).
* [**`CONTRIBUTING.md`**](./CONTRIBUTING.md) — Development setup, coding standards, and pull request checklist.
* [**`SECURITY.md`**](./SECURITY.md) — Security model and private vulnerability reporting.
* [**`CODE_OF_CONDUCT.md`**](./CODE_OF_CONDUCT.md) — Community guidelines.

## 📄 License

Distributed under the [MIT License](./LICENSE).
