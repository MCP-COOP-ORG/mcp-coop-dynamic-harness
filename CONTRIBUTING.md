# Contributing to MCP-COOP Dynamic Harness

Thank you for your interest in contributing to **MCP-COOP Dynamic Harness**!

## Development Setup

### Prerequisites
- **Python 3.12+**
- **Docker** & **Docker Compose** (for running the full PostgreSQL 18 `pgvector` + Redis 7 + Core stack)

### Local Environment
```bash
git clone https://github.com/MCP-COOP-ORG/mcp-coop-dynamic-harness.git
cd mcp-coop-dynamic-harness

python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Verification Before Opening a Pull Request

Every pull request must pass all checks enforced by GitHub Actions (`.github/workflows/ci.yml`):

```bash
# 1. Unit tests & golden routing evals (must stay green)
.venv/bin/pytest -q

# 2. Linting and static type checking
.venv/bin/ruff check src/core/ tests/
.venv/bin/pyright src/core/

# 3. Context Graph DAG validation (zero broken links or missing files)
.venv/bin/python -c "from pathlib import Path; from src.core.graph import ContextGraphService; r = ContextGraphService(Path.cwd()).validate(); assert r.is_valid, r; print(r)"

# 4. Global thin plugin parity (plugins/mcp-coop and .agents/plugins/mcp-coop must stay byte-identical)
diff -rq plugins/mcp-coop .agents/plugins/mcp-coop
```

## Architectural Invariants

Please preserve these core invariants when proposing changes:

1. **Zero Local FS in Core Server:** `src/core/` must remain cloud-native and never depend on reading/writing a developer's local host filesystem at runtime.
2. **Tenant & Project Isolation:** All persisted data (`memories`, `project_context_nodes`, `harness_components`, `session_compactions`, `oauth_*`, `mcp_tasks`) must enforce `(tenant_id, project_id)` isolation via `AuthContext`.
3. **MCP Tool Name Length Budget:** Full tool names (`mcp_mcp-coop_harness_<tool>`) must stay **≤ 60 characters** (Cursor limit: 60; OpenAI/Anthropic/Gemini limit: 64).
4. **Thin Plugin Purity:** `plugins/mcp-coop/` must NOT include `rules/AGENTS.md` or heavy host CLI dependencies; `hooks/bridge.sh` must remain POSIX `sh`, fail-open, and complete within ≤3s.
5. **No Secrets or PII in Tests/Fixtures:** Never commit `.env`, API keys, database dumps, or personal local paths (`/Users/<name>`). Use synthetic paths such as `/Users/dev/...`.
6. **Legacy CLI (`src/cli/`):** Kept as an archived reference only — do not add new active runtime dependencies on `src/cli/`.

## Commit Style & Pull Requests

- Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat(mcp): ...`, `fix(hooks): ...`, `docs: ...`, `refactor(core): ...`, `test: ...`).
- Keep pull requests focused on a single logical change.
- Update `.context/` entities or `specs/` if you introduce new modules, contracts, or architectural decisions (ADRs).
- All PRs are merged via **Squash and merge** into `main`.

## Code of Conduct

All contributors are expected to follow our [Code of Conduct](./CODE_OF_CONDUCT.md).
