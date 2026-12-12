"""Чистый ASGI-middleware аутентификации (OAuth 2.1 Bearer JWT + Dev Tenant Context).

Почему используется Pure ASGI вместо `Starlette BaseHTTPMiddleware`:
- `BaseHTTPMiddleware` оборачивает обработчик в отдельный TaskGroup/MemoryObjectStream, что
  ломает распространение `ContextVar` и буферизует потоковые ответы SSE / `StreamableHTTPASGIApp`
  шлюза FastMCP `/mcp`.
- Pure ASGI гарантирует корректную установку и сброс `AuthContext` в `try ... finally`
  на уровне того же asyncio-контекста запроса.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.core.auth.jwt_service import JWTService
from src.core.auth.models import (
    AuthContext,
    OAuthError,
    OAuthErrorResponse,
    reset_current_auth_context,
    set_current_auth_context,
)
from src.core.config import (
    DEFAULT_DEV_CLIENT_ID,
    DEFAULT_DEV_USER_ID,
    X_TENANT_ID_HEADER,
    CoreSettings,
    get_settings,
)
from src.core.enums import AuthMode

if TYPE_CHECKING:
    from starlette.requests import Request

# Публичные маршруты, доступные без Bearer-токена в обоих режимах (dev и oauth).
PUBLIC_EXACT_PATHS: frozenset[str] = frozenset(
    {"/health", "/docs", "/openapi.json", "/redoc", "/favicon.ico"}
)
PUBLIC_PATH_PREFIXES: tuple[str, ...] = ("/.well-known/", "/oauth/")
PROTECTED_PATH_PREFIXES: tuple[str, ...] = ("/mcp", "/api/")
TENANT_ID_PATTERN: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9._:-]{1,64}$")
SAFE_HOST_PATTERN: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9.\-:\[\]]{1,255}$")
ALLOWED_FORWARDED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
OAUTH_PROTECTED_RESOURCE_WELL_KNOWN_PATH: str = "/.well-known/oauth-protected-resource"
MCP_RESOURCE_PATH: str = "/mcp"
DEFAULT_FALLBACK_PORT: int = 8787
BEARER_PREFIX: str = "bearer "


def _extract_asgi_headers(raw_headers: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    """Преобразует список байтовых заголовков ASGI в словарь с ключами в нижнем регистре."""
    result: dict[str, str] = {}
    for name_bytes, value_bytes in raw_headers:
        result[name_bytes.decode("latin-1").lower()] = value_bytes.decode("latin-1")
    return result


def resolve_request_base_url(
    scope_or_request: Mapping[str, Any] | Request,
    settings: CoreSettings | None = None,
) -> str:
    """Определяет канонический публичный base URL для `WWW-Authenticate` и Discovery метаданных."""
    if settings is not None and settings.public_base_url.strip():
        return settings.public_base_url.strip().rstrip("/")

    if isinstance(scope_or_request, Mapping):
        scope: Mapping[str, Any] = scope_or_request
    else:
        scope = scope_or_request.scope

    headers = _extract_asgi_headers(scope.get("headers", ()))
    forwarded_proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    raw_scheme = str(scope.get("scheme") or "http").strip().lower()
    proto = (
        forwarded_proto
        if forwarded_proto in ALLOWED_FORWARDED_SCHEMES
        else (raw_scheme if raw_scheme in ALLOWED_FORWARDED_SCHEMES else "http")
    )

    forwarded_host = headers.get("x-forwarded-host", "").split(",")[0].strip()
    raw_host = forwarded_host or headers.get("host", "").strip()
    if raw_host and SAFE_HOST_PATTERN.fullmatch(raw_host) is not None:
        host = raw_host
    else:
        port = settings.port if settings is not None else DEFAULT_FALLBACK_PORT
        host = f"127.0.0.1:{port}"
    return f"{proto}://{host}".rstrip("/")


def is_public_path(path: str) -> bool:
    """Проверяет, относится ли путь к публичным маршрутам Discovery, OAuth или диагностики."""
    if path in PUBLIC_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in PUBLIC_PATH_PREFIXES)


def is_protected_path(path: str) -> bool:
    """Проверяет, относится ли путь к явно защищённым префиксам (`/mcp`, `/api/*`)."""
    for prefix in PROTECTED_PATH_PREFIXES:
        if prefix.endswith("/"):
            if path.startswith(prefix):
                return True
        elif path == prefix or path.startswith(f"{prefix}/"):
            return True
    return False


def _build_www_authenticate_header(base_url: str, error_code: str | None = None) -> str:
    """Формирует заголовок `WWW-Authenticate` по RFC 9728 §5.1 для MCP-клиентов."""
    metadata_url = f"{base_url}{OAUTH_PROTECTED_RESOURCE_WELL_KNOWN_PATH}"
    if error_code:
        return f'Bearer resource_metadata="{metadata_url}", error="{error_code}"'
    return f'Bearer resource_metadata="{metadata_url}"'


class AuthMiddleware:
    """Pure ASGI middleware для проверки OAuth 2.1 Bearer JWT и изоляции `AuthContext`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app: ASGIApp = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Обрабатывает HTTP-запрос, устанавливая `scope['state']['auth']` и `ContextVar`."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        if is_public_path(path):
            await self.app(scope, receive, send)
            return

        app_obj = scope.get("app")
        app_state = getattr(app_obj, "state", None)
        settings: CoreSettings = getattr(app_state, "settings", None) or get_settings()
        headers = _extract_asgi_headers(scope.get("headers", ()))
        base_url = resolve_request_base_url(scope, settings)

        auth_header = headers.get("authorization", "").strip()
        auth_ctx: AuthContext

        if auth_header:
            if not auth_header.lower().startswith(BEARER_PREFIX):
                await self._send_unauthorized(
                    scope,
                    receive,
                    send,
                    base_url=base_url,
                    error_code="invalid_token",
                    description="Authorization header must use Bearer scheme",
                )
                return

            token = auth_header[len(BEARER_PREFIX) :].strip()
            if not token:
                await self._send_unauthorized(
                    scope,
                    receive,
                    send,
                    base_url=base_url,
                    error_code="invalid_token",
                    description="Bearer access token must not be empty",
                )
                return

            try:
                auth_ctx = JWTService(settings).verify_access_token(
                    token,
                    expected_issuer=base_url,
                    expected_audience=f"{base_url}{MCP_RESOURCE_PATH}",
                )
            except OAuthError as exc:
                await self._send_unauthorized(
                    scope,
                    receive,
                    send,
                    base_url=base_url,
                    error_code=exc.code,
                    description=exc.description,
                )
                return
        elif settings.auth_mode == AuthMode.OAUTH:
            await self._send_unauthorized(
                scope,
                receive,
                send,
                base_url=base_url,
                error_code=None,
                description="Bearer access token is required",
            )
            return
        else:
            raw_tenant = headers.get(X_TENANT_ID_HEADER.lower(), "").strip()
            if raw_tenant:
                if TENANT_ID_PATTERN.fullmatch(raw_tenant) is None:
                    response = JSONResponse(
                        status_code=400,
                        content=OAuthErrorResponse(
                            error="invalid_request",
                            error_description="Invalid X-Tenant-ID header format",
                        ).model_dump(),
                    )
                    await response(scope, receive, send)
                    return
                tenant_id = raw_tenant
            else:
                tenant_id = settings.default_tenant_id

            auth_ctx = AuthContext(
                tenant_id=tenant_id,
                user_id=DEFAULT_DEV_USER_ID,
                client_id=DEFAULT_DEV_CLIENT_ID,
                scopes=settings.oauth_scopes_tuple,
                auth_mode=AuthMode.DEV,
            )

        scope_state = scope.setdefault("state", {})
        if isinstance(scope_state, dict):
            scope_state["auth"] = auth_ctx

        ctx_token = set_current_auth_context(auth_ctx)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_auth_context(ctx_token)

    @staticmethod
    async def _send_unauthorized(
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        base_url: str,
        error_code: str | None,
        description: str,
    ) -> None:
        """Отправляет ответ `401 Unauthorized` с RFC 9728 заголовком `WWW-Authenticate`."""
        response = JSONResponse(
            status_code=401,
            content=OAuthErrorResponse(
                error=error_code or "invalid_token",
                error_description=description,
            ).model_dump(),
            headers={
                "WWW-Authenticate": _build_www_authenticate_header(base_url, error_code=error_code),
                "Cache-Control": "no-store",
            },
        )
        await response(scope, receive, send)


__all__ = [
    "BEARER_PREFIX",
    "OAUTH_PROTECTED_RESOURCE_WELL_KNOWN_PATH",
    "PROTECTED_PATH_PREFIXES",
    "PUBLIC_EXACT_PATHS",
    "PUBLIC_PATH_PREFIXES",
    "TENANT_ID_PATTERN",
    "AuthMiddleware",
    "is_protected_path",
    "is_public_path",
    "resolve_request_base_url",
]
