"""Регресс-тест качества Dynamic Harness на реальном Golden Eval Dataset (`tests/evals/rag_routing_golden.jsonl`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.core.main import create_app as _create_app  # noqa: F401
from src.core.harness.dynamic_rag import select_dynamic_components_for_prompt

GOLDEN_RAG_PATH: Path = Path(__file__).resolve().parents[1] / "evals" / "rag_routing_golden.jsonl"
MIN_TARGETED_RECALL: float = 0.70


@pytest.mark.asyncio
async def test_golden_rag_routing_zero_cross_stack_and_short_confirm_noise() -> None:
    """Проверяет 0% кросс-стековых утечек, 0% шума на коротких подтверждениях и recall на 199 реальных промптах."""
    assert GOLDEN_RAG_PATH.is_file(), f"Missing golden dataset: {GOLDEN_RAG_PATH}"
    items = [
        json.loads(line)
        for line in GOLDEN_RAG_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(items) >= 100

    cross_stack_leaks = 0
    short_confirm_leaks = 0
    targeted_total = 0
    targeted_hits = 0

    for item in items:
        res = await select_dynamic_components_for_prompt(
            prompt=str(item["prompt"]),
            stack_tags=list(item["stack_tags"]),
            db=None,
        )
        matched_slugs = {r.slug for r in res.rules} | {s.slug for s in res.skills}
        forbidden = set(item.get("forbidden") or ())
        if matched_slugs & forbidden:
            cross_stack_leaks += 1

        if item.get("category") == "short_confirm" and matched_slugs:
            short_confirm_leaks += 1

        expected_any = set(item.get("expected_any") or ())
        if expected_any:
            targeted_total += 1
            if matched_slugs & expected_any:
                targeted_hits += 1

    assert cross_stack_leaks == 0, f"Cross-stack leaks detected: {cross_stack_leaks}"
    assert short_confirm_leaks == 0, f"Short-confirm leaks detected: {short_confirm_leaks}"
    recall = targeted_hits / max(1, targeted_total)
    assert recall >= MIN_TARGETED_RECALL, (
        f"Targeted recall {recall:.2%} ({targeted_hits}/{targeted_total}) < {MIN_TARGETED_RECALL:.0%}"
    )


def test_hook_payload_trimming_drops_bloated_fields() -> None:
    """Проверяет, что `_sanitize_hook_payload_for_storage` вырезает `transcript_tail`/`context_index_md` и обрезает длинный `result`."""
    from src.core.api.deps import MAX_LOGGED_FIELD_CHARS, _sanitize_hook_payload_for_storage

    raw = {
        "conversationId": "conv-1",
        "transcript_tail": "X" * 50000,
        "context_index_md": "Y" * 20000,
        "result": "Z" * 5000,
        "toolCall": {"name": "write_file", "args": {"Content": "A" * 4000, "Path": "/tmp/a.py"}},
    }
    compact = _sanitize_hook_payload_for_storage(raw)
    assert "transcript_tail" not in compact
    assert "context_index_md" not in compact
    assert len(compact["result"]) <= MAX_LOGGED_FIELD_CHARS + 20
    assert compact["result"].endswith("...[truncated]")
    assert compact["toolCall"]["args"]["Path"] == "/tmp/a.py"
    assert compact["toolCall"]["args"]["Content"].endswith("...[truncated]")
