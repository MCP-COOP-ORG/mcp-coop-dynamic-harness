"""Модуль двухпротокольного подтверждения опасных операций (MCP Elicitation, Layer 2).

Обеспечивает трёхступенчатую политику подтверждения изменений Harness после фазы `HARNESS_PROBE`:
1. Явный флаг `confirmed=True` (без лишних раунд-трипов).
2. Протокол `2026-07-28` (`stateless multi-round-trip` через `InputRequiredResult` и `ctx.input_responses`).
3. Протокол `2025-06-18`/`2025-11-25` (через `ctx.elicit(...)` с безопасным перехватом `NoBackChannelError` в `stateless_http=True`).
4. Структурированный безопасный fallback `status="confirmation_required"` (`persisted=False`) при отсутствии поддержки Elicitation.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from mcp.server.elicitation import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
    render_elicitation_schema,
)
from mcp.server.mcpserver import Context
from mcp.shared.exceptions import NoBackChannelError
from mcp.types import (
    LATEST_PROTOCOL_VERSION,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
)
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("mcp_coop.core.mcp.elicitation")

ELICITATION_2026_PROTOCOL_VERSION: str = LATEST_PROTOCOL_VERSION
ELICITATION_CONFIRM_FIELD_KEY: str = "confirm"
ELICITATION_ACTION_ACCEPT: str = "accept"

CONFIRMATION_STATUS_REQUIRED: str = "confirmation_required"
CONFIRMATION_STATUS_CANCELLED: str = "cancelled"

MODE_EXPLICIT_FLAG: str = "explicit_flag"
MODE_ELICITATION_2026: str = "elicitation_2026"
MODE_ELICITATION_2025: str = "elicitation_2025"
MODE_FALLBACK_REQUIRED: str = "fallback_required"

CONFIRMATION_FALLBACK_MESSAGE: str = (
    "Harness probe approved. Confirm via MCP Elicitation or re-call with confirmed=true to persist."
)


class HarnessConfirmationSchema(BaseModel):
    """Форма подтверждения публикации или изменения компонента Harness."""

    confirmed: bool = Field(
        description="Confirm applying and persisting this probed Harness component."
    )


class ConfirmationDecision(BaseModel):
    """Итоговое решение механизма подтверждения перед записью компонента в БД."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    cancelled: bool = False
    mode: str
    input_required: InputRequiredResult | None = None
    fallback_payload: dict[str, Any] | None = None


def build_confirmation_fallback_payload(
    *,
    slug: str,
    component_type: str,
    title: str,
    scope: str,
    stack_tags: list[str],
    probe_score: float,
    probe_reason: str,
) -> dict[str, Any]:
    """Формирует структурированный ответ `confirmation_required` без записи в PostgreSQL."""
    return {
        "status": CONFIRMATION_STATUS_REQUIRED,
        "persisted": False,
        "probed": True,
        "slug": slug,
        "component_type": component_type,
        "title": title,
        "scope": scope,
        "stack_tags": list(stack_tags),
        "score": round(float(probe_score), 3),
        "reason": probe_reason,
        "message": CONFIRMATION_FALLBACK_MESSAGE,
    }


def _safe_client_capabilities(ctx: Context[Any, Any] | None) -> Any:
    """Безопасно извлекает `client_capabilities` без исключения вне активного запроса."""
    if ctx is None or getattr(ctx, "_request_context", None) is None:
        return None
    try:
        return ctx.client_capabilities
    except (ValueError, AttributeError):
        return None


async def resolve_harness_confirmation(
    *,
    ctx: Context[Any, Any] | None,
    slug: str,
    component_type: str,
    title: str,
    scope: str,
    stack_tags: list[str],
    probe_score: float,
    probe_reason: str,
    confirmed: bool = False,
) -> ConfirmationDecision:
    """Определяет возможность сохранения проверенного кандидата Harness с учётом протокола клиента."""
    if confirmed is True:
        return ConfirmationDecision(approved=True, mode=MODE_EXPLICIT_FLAG)

    if ctx is not None and ctx.input_responses:
        req_state = getattr(ctx, "request_state", None)
        if req_state is not None and str(req_state) != slug:
            logger.warning(
                "Elicitation request_state mismatch for slug '%s' (received '%s'); rejecting",
                slug,
                req_state,
            )
            return ConfirmationDecision(
                approved=False,
                cancelled=True,
                mode=MODE_ELICITATION_2026,
            )

        resp = ctx.input_responses.get(ELICITATION_CONFIRM_FIELD_KEY)
        if isinstance(resp, Mapping):
            action = resp.get("action")
            raw_content = resp.get("content")
        else:
            action = getattr(resp, "action", None)
            raw_content = getattr(resp, "content", None)
        content: Mapping[str, Any] = raw_content if isinstance(raw_content, Mapping) else {}
        if action == ELICITATION_ACTION_ACCEPT and bool(content.get("confirmed")):
            return ConfirmationDecision(approved=True, mode=MODE_ELICITATION_2026)
        return ConfirmationDecision(
            approved=False,
            cancelled=True,
            mode=MODE_ELICITATION_2026,
        )

    caps = _safe_client_capabilities(ctx)
    has_elicit = bool(caps is not None and getattr(caps, "elicitation", None) is not None)

    if ctx is not None and has_elicit:
        preview_msg = (
            f"Confirm persisting {component_type} '{slug}' "
            f"(title='{title}', scope={scope}, tags={stack_tags}, probe_score={probe_score:.2f})?"
        )
        protocol_version = ctx.protocol_version or ""
        if protocol_version >= ELICITATION_2026_PROTOCOL_VERSION:
            return ConfirmationDecision(
                approved=False,
                mode=MODE_ELICITATION_2026,
                input_required=InputRequiredResult(
                    input_requests={
                        ELICITATION_CONFIRM_FIELD_KEY: ElicitRequest(
                            params=ElicitRequestFormParams(
                                message=preview_msg,
                                requested_schema=render_elicitation_schema(
                                    HarnessConfirmationSchema
                                ),
                            )
                        )
                    },
                    request_state=slug,
                ),
            )

        try:
            elicit_res = await ctx.elicit(preview_msg, HarnessConfirmationSchema)
            if isinstance(elicit_res, AcceptedElicitation):
                is_confirmed = bool(getattr(elicit_res.data, "confirmed", False))
                return ConfirmationDecision(
                    approved=is_confirmed,
                    cancelled=not is_confirmed,
                    mode=MODE_ELICITATION_2025,
                )
            if isinstance(elicit_res, (DeclinedElicitation, CancelledElicitation)):
                return ConfirmationDecision(
                    approved=False,
                    cancelled=True,
                    mode=MODE_ELICITATION_2025,
                )
        except NoBackChannelError:
            logger.debug(
                "Elicitation back-channel unavailable for '%s' in stateless HTTP; falling back",
                slug,
            )

    return ConfirmationDecision(
        approved=False,
        mode=MODE_FALLBACK_REQUIRED,
        fallback_payload=build_confirmation_fallback_payload(
            slug=slug,
            component_type=component_type,
            title=title,
            scope=scope,
            stack_tags=stack_tags,
            probe_score=probe_score,
            probe_reason=probe_reason,
        ),
    )


__all__ = [
    "CONFIRMATION_FALLBACK_MESSAGE",
    "CONFIRMATION_STATUS_CANCELLED",
    "CONFIRMATION_STATUS_REQUIRED",
    "ELICITATION_2026_PROTOCOL_VERSION",
    "ELICITATION_CONFIRM_FIELD_KEY",
    "MODE_ELICITATION_2025",
    "MODE_ELICITATION_2026",
    "MODE_EXPLICIT_FLAG",
    "MODE_FALLBACK_REQUIRED",
    "ConfirmationDecision",
    "HarnessConfirmationSchema",
    "build_confirmation_fallback_payload",
    "resolve_harness_confirmation",
]
