"""Регресс-тест качества Dynamic Harness на реальном Golden Eval Dataset (`tests/evals/rag_routing_golden.jsonl`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.core.harness.dynamic_rag import select_dynamic_components_for_prompt
from src.core.main import create_app as _create_app  # noqa: F401

GOLDEN_RAG_PATH: Path = Path(__file__).resolve().parents[1] / "evals" / "rag_routing_golden.jsonl"
GOLDEN_SKILLS_PATH: Path = Path(__file__).resolve().parents[1] / "evals" / "skills_routing_golden.jsonl"
SEED_PATH: Path = Path(__file__).resolve().parents[2] / "seeds" / "harness-seed.json"
MIN_TARGETED_RECALL: float = 0.70
MIN_SKILLS_GOLDEN_RECALL: float = 0.90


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


def test_all_seed_skills_non_empty_with_keywords() -> None:
    """Проверяет, что в `seeds/harness-seed.json` нет пустых заглушек и все семантические скиллы имеют SEO-ключи."""
    data = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    components = data["components"]
    empty_slugs = [c["slug"] for c in components if not (c.get("content") or "").strip()]
    assert not empty_slugs, f"Empty harness components found: {empty_slugs}"

    disabled_skills = [
        c["slug"]
        for c in components
        if c.get("component_type") == "skill" and c.get("status") != "composed"
    ]
    assert not disabled_skills, f"Skills must have status='composed': {disabled_skills}"

    missing_kw = [
        c["slug"]
        for c in components
        if c.get("component_type") == "skill"
        and c.get("metadata", {}).get("execution_mode") == "semantic"
        and not c.get("metadata", {}).get("keywords")
    ]
    assert not missing_kw, f"Semantic skills missing keywords: {missing_kw}"


@pytest.mark.asyncio
async def test_skills_routing_golden_dataset_offline() -> None:
    """Проверяет маршрутизацию всех 33 семантических скиллов, пограничных пар и кросс-стековой изоляции."""
    assert GOLDEN_SKILLS_PATH.is_file(), f"Missing skills golden dataset: {GOLDEN_SKILLS_PATH}"
    items = [
        json.loads(line)
        for line in GOLDEN_SKILLS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(items) >= 40

    forbidden_hits: list[str] = []
    empty_leaks: list[str] = []
    misses: list[str] = []
    targeted_total = 0

    for item in items:
        res = await select_dynamic_components_for_prompt(
            prompt=str(item["prompt"]),
            stack_tags=list(item["stack_tags"]),
            db=None,
        )
        matched_skills = {s.slug for s in res.skills}
        matched_all = matched_skills | {r.slug for r in res.rules}

        forbidden = set(item.get("forbidden_skills") or ())
        if matched_skills & forbidden:
            forbidden_hits.append(f"{item['id']}: leaked {sorted(matched_skills & forbidden)}")

        if item.get("expected_empty") and matched_all:
            empty_leaks.append(f"{item['id']}: leaked {sorted(matched_all)}")

        expected_any = set(item.get("expected_any") or ())
        if expected_any:
            targeted_total += 1
            if not (matched_skills & expected_any):
                misses.append(f"{item['id']}: expected {sorted(expected_any)}, got {sorted(matched_skills)}")

    assert not forbidden_hits, f"Forbidden skill leaks: {forbidden_hits}"
    assert not empty_leaks, f"Empty-prompt leaks: {empty_leaks}"
    recall = (targeted_total - len(misses)) / max(1, targeted_total)
    assert recall >= MIN_SKILLS_GOLDEN_RECALL, (
        f"Skills golden recall {recall:.2%} ({targeted_total - len(misses)}/{targeted_total}) "
        f"< {MIN_SKILLS_GOLDEN_RECALL:.0%}. Misses: {misses}"
    )
