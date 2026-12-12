"""Облачные MCP Prompts (`record-lesson`, `audit-harness`, `plan-with-context`, Layer 2: MCP Server).

Предоставляет 3 переиспользуемых шаблона инструкций для ИИ-агента, связывающих
ресурсы `coop://` и облачные инструменты `MCPToolName` в единые рабочие сценарии.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def register_mcp_prompts(mcp_server: MCPServer) -> None:
    """Регистрирует 3 стандартных промпта фабрики в нативном `MCPServer`."""

    @mcp_server.prompt(
        name="record-lesson",
        title="Record Verified Bug Lesson",
        description="Structured workflow to deduplicate and record a verified bug fix into long-term factory memory.",
    )
    def prompt_record_lesson(
        symptom: str = "",
        root_cause: str = "",
        fix: str = "",
    ) -> str:
        """Формирует пошаговый чеклист фиксации нового урока в долгосрочной памяти."""
        clean_symptom = symptom.strip() or "<exact error message, traceback, or failure condition>"
        clean_root_cause = root_cause.strip() or "<verified root cause>"
        clean_fix = fix.strip() or "<minimal, verified fix steps>"
        return (
            "Record a verified bug lesson into MCP-COOP Factory long-term memory:\n\n"
            f"1. **Check for duplicates first:** Call `coop_search_memory(query={clean_symptom!r}, include_compactions=False)` "
            "to verify whether a matching solution already exists.\n"
            "2. **Synthesize concise fields:**\n"
            f"   - `title`: short descriptive summary of the bug and fix\n"
            f"   - `error_symptom`: {clean_symptom}\n"
            f"   - `solution`: Root cause: {clean_root_cause}. Fix: {clean_fix}\n"
            "   - `stack_tags`: relevant lowercase stack tags (e.g. `['python', 'fastapi']`)\n"
            "   - `project_id`: logical project slug (optional; `tenant_id` is resolved server-side from your token)\n"
            "3. **Persist the lesson:** Call `coop_learn_memory(...)` and confirm `stored: true` in the response."
        )

    @mcp_server.prompt(
        name="audit-harness",
        title="Audit Project Harness & Skills",
        description="Audit active Harness rules, skills, and factory health, then propose targeted improvements.",
    )
    def prompt_audit_harness(
        project_id: str = "",
        focus: str = "",
    ) -> str:
        """Формирует сценарий аудита компонентов Harness и публикации недостающих навыков."""
        target_project = project_id.strip() or "default"
        target_focus = focus.strip() or "coverage gaps, recurring errors, and missing domain skills"
        return (
            f"Audit the MCP-COOP Harness configuration for project `{target_project}` (focus: {target_focus}):\n\n"
            "1. **Inspect runtime & catalog:**\n"
            "   - Read resource `coop://factory/status` (or call `coop_get_factory_status`).\n"
            "   - Read resource `coop://skills/catalog` to inspect currently composed skills and rules.\n"
            f"2. **Review project context & recent issues:**\n"
            f"   - Read `coop://project/{target_project}/memories/recent` to spot repeated failures.\n"
            "3. **Inspect full skill bodies where needed:** Call `coop_get_skill(slug=...)` before proposing edits.\n"
            "4. **Propose or publish improvements:**\n"
            "   - Use `coop_propose_harness_edit` for guardrails, system prompts, or tool guidance.\n"
            "   - Use `coop_publish_skill` for new reusable skills (`SKILL.md`)."
        )

    @mcp_server.prompt(
        name="plan-with-context",
        title="Plan Architecture with Context Graph",
        description="Plan a multi-step engineering change grounded in the cloud Context Graph and past session compactions.",
    )
    def prompt_plan_with_context(
        goal: str = "",
        project_id: str = "",
    ) -> str:
        """Формирует пошаговый план проектирования с опорой на Контекстный Граф и историю `/compact`."""
        clean_goal = goal.strip() or "<describe the architectural or implementation goal>"
        target_project = project_id.strip() or "default"
        return (
            f"Plan the implementation for `{target_project}` toward goal: {clean_goal}\n\n"
            "1. **Load architectural map:**\n"
            f"   - Read resource `coop://project/{target_project}/context-index`.\n"
            f"   - Call `coop_query_context_graph(project_id={target_project!r})` around impacted modules (`depth=2`).\n"
            "2. **Retrieve historical context & past compactions:**\n"
            f"   - Call `coop_search_memory(query={clean_goal!r}, include_compactions=True, project_id={target_project!r})`.\n"
            "3. **Design in small, verifiable iterations:**\n"
            "   - Break changes into small steps (`Plan -> Step -> Verify`), preserving existing contracts and dependencies.\n"
            "4. **Keep the cloud Context Graph synchronized:**\n"
            f"   - After modifying modules or contracts, call `coop_upsert_context_node(project_id={target_project!r}, ...)` "
            "with updated `files`, `depends_on`, and `trace_note`."
        )


__all__ = ["register_mcp_prompts"]
