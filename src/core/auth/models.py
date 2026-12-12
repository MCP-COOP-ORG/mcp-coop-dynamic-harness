"""Доменные контракты контекста аутентификации и DTO OAuth 2.1 (Layer 2: Auth Foundation).

Определяет иммутабельную модель `AuthContext`, безопасную изоляцию контекста запроса
через `contextvars.ContextVar` (совместимую с асинхронными задачами и MCP-инструментами),
а также контракты Dynamic Client Registration (RFC 7591) и токенов OAuth 2.1.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from src.core.config import (
    DEFAULT_DEV_CLIENT_ID,
    DEFAULT_DEV_USER_ID,
    DEFAULT_OAUTH_SCOPES,
    DEFAULT_TENANT_ID,
    CoreSettings,
)
from src.core.enums import AuthMode

if TYPE_CHECKING:
    from starlette.requests import Request

# Административный scope, предоставляющий полный доступ ко всем операциям тенанта.
ADMIN_SCOPE: str = "mcp:admin"


class AuthContext(BaseModel):
    """Иммутабельный контекст авторизованного вызова для HTTP API и FastMCP инструментов.

    Почему используется frozen BaseModel:
    - Гарантирует, что обработчики маршрутов и сервисы БД не смогут случайно мутировать
      `tenant_id` или список `scopes` внутри жизненного цикла запроса.
    """

    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    auth_mode: AuthMode = AuthMode.DEV

    def has_scope(self, scope: str) -> bool:
        """Проверяет наличие требуемого разрешения или полного административного scope."""
        return scope in self.scopes or ADMIN_SCOPE in self.scopes


_AUTH_CONTEXT_VAR: ContextVar[AuthContext | None] = ContextVar(
    "mcp_coop_auth_context",
    default=None,
)


def build_default_dev_auth_context(default_tenant_id: str = DEFAULT_TENANT_ID) -> AuthContext:
    """Создаёт дефолтный локальный AuthContext для режима `AUTH_MODE=dev` и прямых тестов."""
    return AuthContext(
        tenant_id=default_tenant_id,
        user_id=DEFAULT_DEV_USER_ID,
        client_id=DEFAULT_DEV_CLIENT_ID,
        scopes=DEFAULT_OAUTH_SCOPES,
        auth_mode=AuthMode.DEV,
    )


def get_current_auth_context(default_tenant_id: str = DEFAULT_TENANT_ID) -> AuthContext:
    """Возвращает активный AuthContext запроса или безопасный dev-контекст по умолчанию."""
    current = _AUTH_CONTEXT_VAR.get()
    if current is not None:
        return current
    return build_default_dev_auth_context(default_tenant_id=default_tenant_id)


def get_current_auth_context_or_none() -> AuthContext | None:
    """Возвращает активный AuthContext без подстановки dev-фолбэка (для строгих проверок)."""
    return _AUTH_CONTEXT_VAR.get()


def set_current_auth_context(ctx: AuthContext) -> Token[AuthContext | None]:
    """Устанавливает AuthContext в текущий asyncio ContextVar с возвратом токена сброса."""
    return _AUTH_CONTEXT_VAR.set(ctx)


def reset_current_auth_context(token: Token[AuthContext | None]) -> None:
    """Сбрасывает AuthContext по завершении ASGI-запроса (вызывается в блоке finally)."""
    _AUTH_CONTEXT_VAR.reset(token)


def resolve_auth_context_from_request(
    request: Request,
    settings: CoreSettings | None = None,
) -> AuthContext:
    """Извлекает AuthContext из `request.state.auth` с фолбэком на ContextVar/dev-дефолт."""
    state_auth = getattr(request.state, "auth", None)
    if isinstance(state_auth, AuthContext):
        return state_auth
    fallback_tenant = settings.default_tenant_id if settings is not None else DEFAULT_TENANT_ID
    return get_current_auth_context(default_tenant_id=fallback_tenant)


class DynamicClientRegisterRequest(BaseModel):
    """Запрос динамической регистрации OAuth 2.1 клиента (RFC 7591 / MCP DCR)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    client_name: str = ""
    redirect_uris: list[str] = Field(default_factory=list)
    grant_types: list[str] | None = None
    response_types: list[str] | None = None
    token_endpoint_auth_method: str | None = None
    scope: str | None = None


class OAuthTokenResponse(BaseModel):
    """Стандартный успешный ответ `/oauth/token` (RFC 6749 §5.1 / OAuth 2.1)."""

    model_config = ConfigDict(frozen=True)

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str | None = None
    scope: str = ""


class OAuthErrorResponse(BaseModel):
    """Стандартный JSON-ответ об ошибке OAuth 2.1 (RFC 6749 §5.2)."""

    model_config = ConfigDict(frozen=True)

    error: str
    error_description: str = ""


class OAuthError(Exception):
    """Доменное исключение OAuth 2.1, транслируемое HTTP-слоем в 400/401/503 JSON-ответ."""

    def __init__(self, code: str, description: str, status_code: int = 400) -> None:
        self.code: str = code
        self.description: str = description
        self.status_code: int = status_code
        super().__init__(f"{code}: {description}")


__all__ = [
    "ADMIN_SCOPE",
    "AuthContext",
    "DynamicClientRegisterRequest",
    "OAuthError",
    "OAuthErrorResponse",
    "OAuthTokenResponse",
    "build_default_dev_auth_context",
    "get_current_auth_context",
    "get_current_auth_context_or_none",
    "reset_current_auth_context",
    "resolve_auth_context_from_request",
    "set_current_auth_context",
]
