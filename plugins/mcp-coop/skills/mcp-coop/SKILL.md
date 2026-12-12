---
name: mcp-coop
description: >-
  Use MCP-COOP cloud tools for semantic skills, cross-session memory, and architecture graph. Activate on PreInvocation skill hints, recurring bugs, planning, or architectural edits.
---

# MCP-COOP Factory Cloud Workflow

Use the connected `harness-factory` MCP 2+ server across all repositories without modifying local CLI configs.

## Tool Routing Rules
1. **Skill Hints (`[Available Skill Hint]: <slug>`)**: Immediately call `coop_get_skill(slug="<slug>")` to load full stack instructions before coding.
2. **Debugging & Planning**: Call `coop_search_memory(query, include_compactions=True)` and read `coop://project/{project_id}/context-index` (or call `coop_query_context_graph`) before modifying code.
3. **After Fixing a Bug**: Persist the verified root cause and fix using `coop_learn_memory(title, error_symptom, solution, stack_tags, project_id)`.
4. **After Architectural Changes**: Update the cloud knowledge graph via `coop_upsert_context_node(...)`.
5. **Diagnostics & Maintenance**: Use `coop_get_factory_status` (renders status MCP App), `coop_run_maintenance` (async MCP Task), and prompts `record-lesson`, `audit-harness`, `plan-with-context`.

Pass a logical `project_id` (repo name/slug); `tenant_id` is resolved server-side from your auth token.
