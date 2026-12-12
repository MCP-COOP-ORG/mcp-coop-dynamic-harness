## Summary
<!-- Describe what this PR changes and why. -->

## Type of Change
- [ ] Bug fix (`fix`)
- [ ] New feature (`feat`)
- [ ] Refactor / Architecture (`refactor`)
- [ ] Documentation / Context Graph (`docs`)
- [ ] Tests / Evals (`test`)
- [ ] Chore / CI (`chore`)

## Verification Checklist
- [ ] `.venv/bin/pytest -q` passes (including golden routing evals)
- [ ] `.venv/bin/ruff check src/core/ tests/` passes with 0 errors
- [ ] `.venv/bin/pyright src/core/` passes with 0 errors
- [ ] `ContextGraphService(Path.cwd()).validate()` returns `is_valid=True`
- [ ] `diff -rq plugins/mcp-coop .agents/plugins/mcp-coop` is empty (if plugin files changed)
- [ ] No secrets, `.env` values, or personal local paths (`/Users/<name>`) were introduced
