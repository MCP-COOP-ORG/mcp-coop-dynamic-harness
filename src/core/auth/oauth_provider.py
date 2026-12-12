"""Репозиторий PostgreSQL и сервис OAuth 2.1 / RFC 9728 / RFC 8414 / RFC 7591 DCR (Layer 2: Auth).

Реализует:
- Генерацию метаданных Protected Resource (RFC 9728) и Authorization Server (RFC 8414),
  валидированных официальными Pydantic-моделями `mcp.shared.auth`.
- Динамическую регистрацию клиентов (RFC 7591 DCR) с защитой от Open Redirect / SSRF.
- Поток Authorization Code + обязательный PKCE S256 (без поддержки небезопасного `plain`).
- Одноразовую ротацию `refresh_token` с атомарным `UPDATE ... WHERE revoked_at IS NULL RETURNING`
  и автоматическим отзывом сессии при обнаружении повторного использования (replay).
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthMetadata,
    ProtectedResourceMetadata,
)
from pydantic import BaseModel, ConfigDict

from src.core.auth.jwt_service import (
    PKCE_METHOD_S256,
    JWTService,
    hash_opaque_token,
    verify_pkce_s256,
)
from src.core.auth.models import (
    AuthContext,
    DynamicClientRegisterRequest,
    OAuthError,
    OAuthTokenResponse,
)
from src.core.config import CoreSettings
from src.core.db.postgres import PostgresDatabase
from src.core.enums import AuthMode, OAuthTokenType

logger = logging.getLogger("mcp_coop.core.auth.oauth")

# Разрешённые loopback-хосты для локальных CLI/IDE OAuth-клиентов (RFC 8252 §7.3).
LOOPBACK_REDIRECT_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
SUPPORTED_GRANT_TYPES: frozenset[str] = frozenset({"authorization_code", "refresh_token"})
SUPPORTED_RESPONSE_TYPES: frozenset[str] = frozenset({"code"})
SUPPORTED_AUTH_METHODS: frozenset[str] = frozenset({"none", "client_secret_post"})
PKCE_CHALLENGE_REGEX: re.Pattern[str] = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")
MCP_RESOURCE_PATH: str = "/mcp"

# SQL-константы уровня модуля для 100% прозрачности и проверки контрактов в unit-тестах.
INSERT_OAUTH_CLIENT_SQL: str = """
INSERT INTO oauth_clients (
    client_id,
    client_name,
    client_secret_hash,
    redirect_uris,
    grant_types,
    response_types,
    token_endpoint_auth_method,
    scopes
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8);
"""

SELECT_OAUTH_CLIENT_SQL: str = """
SELECT
    client_id,
    client_name,
    client_secret_hash,
    redirect_uris,
    grant_types,
    response_types,
    token_endpoint_auth_method,
    scopes,
    created_at
FROM oauth_clients
WHERE client_id = $1;
"""

INSERT_OAUTH_TOKEN_SQL: str = """
INSERT INTO oauth_tokens (
    token_hash,
    token_type,
    tenant_id,
    user_id,
    client_id,
    code_challenge,
    redirect_uri,
    resource,
    scopes,
    expires_at
)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10);
"""

CONSUME_OAUTH_TOKEN_SQL: str = """
UPDATE oauth_tokens
SET revoked_at = NOW()
WHERE token_hash = $1
  AND token_type = $2
  AND revoked_at IS NULL
  AND expires_at > NOW()
RETURNING
    token_hash,
    token_type,
    tenant_id,
    user_id,
    client_id,
    code_challenge,
    redirect_uri,
    resource,
    scopes,
    expires_at,
    revoked_at;
"""

SELECT_OAUTH_TOKEN_STATUS_SQL: str = """
SELECT
    token_hash,
    token_type,
    tenant_id,
    user_id,
    client_id,
    expires_at,
    revoked_at
FROM oauth_tokens
WHERE token_hash = $1
  AND token_type = $2;
"""

REVOKE_USER_CLIENT_TOKENS_SQL: str = """
UPDATE oauth_tokens
SET revoked_at = NOW()
WHERE client_id = $1
  AND user_id = $2
  AND revoked_at IS NULL;
"""


def validate_redirect_uri(uri: str) -> str:
    """Проверяет безопасность `redirect_uri` (только HTTPS или loopback HTTP без фрагмента `#`)."""
    candidate = uri.strip()
    if not candidate:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must not be empty", status_code=400)

    parsed = urlsplit(candidate)
    if parsed.fragment:
        raise OAuthError(
            "invalid_redirect_uri",
            "redirect_uri must not contain a URI fragment",
            status_code=400,
        )
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if scheme == "https" and hostname:
        return candidate
    if scheme == "http" and hostname in LOOPBACK_REDIRECT_HOSTS:
        return candidate
    raise OAuthError(
        "invalid_redirect_uri",
        "redirect_uri must use https:// or loopback http:// (127.0.0.1, localhost, [::1])",
        status_code=400,
    )


class ValidatedAuthorizeParams(BaseModel):
    """Проверенные параметры шага согласия `/oauth/authorize` перед отрисовкой формы или выдачей кода."""

    model_config = ConfigDict(frozen=True)

    client_id: str
    client_name: str
    redirect_uri: str
    code_challenge: str
    scopes: tuple[str, ...]
    state: str = ""
    resource: str = ""


class OAuthRepository:
    """Персистентный репозиторий клиентов и токенов OAuth 2.1 поверх PostgreSQL (`asyncpg`)."""

    def __init__(self, db: PostgresDatabase) -> None:
        self._db: PostgresDatabase = db

    async def create_client(
        self,
        *,
        client_id: str,
        client_name: str,
        client_secret_hash: str,
        redirect_uris: list[str],
        grant_types: list[str],
        response_types: list[str],
        token_endpoint_auth_method: str,
        scopes: list[str],
    ) -> None:
        """Сохраняет зарегистрированного OAuth-клиента в таблицу `oauth_clients`."""
        await self._db.pool.execute(
            INSERT_OAUTH_CLIENT_SQL,
            client_id,
            client_name,
            client_secret_hash,
            redirect_uris,
            grant_types,
            response_types,
            token_endpoint_auth_method,
            scopes,
        )

    async def get_client(self, client_id: str) -> Mapping[str, Any] | None:
        """Возвращает запись OAuth-клиента по `client_id` или None."""
        return await self._db.pool.fetchrow(SELECT_OAUTH_CLIENT_SQL, client_id)

    async def save_token(
        self,
        *,
        token_hash: str,
        token_type: OAuthTokenType,
        tenant_id: str,
        user_id: str,
        client_id: str,
        code_challenge: str,
        redirect_uri: str,
        resource: str,
        scopes: list[str],
        expires_at: datetime,
    ) -> None:
        """Записывает SHA-256 хэш `auth_code` или `refresh_token` в таблицу `oauth_tokens`."""
        await self._db.pool.execute(
            INSERT_OAUTH_TOKEN_SQL,
            token_hash,
            str(token_type),
            tenant_id,
            user_id,
            client_id,
            code_challenge,
            redirect_uri,
            resource,
            scopes,
            expires_at,
        )

    async def consume_token(
        self,
        *,
        token_hash: str,
        token_type: OAuthTokenType,
    ) -> Mapping[str, Any] | None:
        """Атомарно помечает токен использованным (revoked_at = NOW()) и возвращает его строку."""
        return await self._db.pool.fetchrow(
            CONSUME_OAUTH_TOKEN_SQL,
            token_hash,
            str(token_type),
        )

    async def get_token_status(
        self,
        *,
        token_hash: str,
        token_type: OAuthTokenType,
    ) -> Mapping[str, Any] | None:
        """Проверяет статус токена при неуспешном consume (для детекции replay)."""
        return await self._db.pool.fetchrow(
            SELECT_OAUTH_TOKEN_STATUS_SQL,
            token_hash,
            str(token_type),
        )

    async def revoke_user_client_tokens(self, *, client_id: str, user_id: str) -> None:
        """Отзывает все активные токены пары `(client_id, user_id)` при инциденте replay."""
        await self._db.pool.execute(
            REVOKE_USER_CLIENT_TOKENS_SQL,
            client_id,
            user_id,
        )


class OAuthService:
    """Сервис бизнес-логики OAuth 2.1: Discovery, DCR, Authorization Code + PKCE S256 и Rotation."""

    def __init__(
        self,
        settings: CoreSettings,
        db: PostgresDatabase | None,
        jwt_service: JWTService | None = None,
    ) -> None:
        self._settings: CoreSettings = settings
        self._db: PostgresDatabase | None = db
        self._jwt: JWTService = jwt_service or JWTService(settings)

    def _require_repo(self) -> OAuthRepository:
        """Гарантирует наличие подключённого пула PostgreSQL для операций хранения OAuth."""
        if self._db is None or not self._db.is_connected:
            raise OAuthError(
                "temporarily_unavailable",
                "PostgreSQL storage is required for OAuth",
                status_code=503,
            )
        return OAuthRepository(self._db)

    def build_protected_resource_metadata(self, base_url: str) -> dict[str, Any]:
        """Собирает RFC 9728 Protected Resource Metadata, совместимый с `mcp.shared.auth`."""
        base = base_url.rstrip("/")
        model = ProtectedResourceMetadata.model_validate(
            {
                "resource": f"{base}{MCP_RESOURCE_PATH}",
                "authorization_servers": [base],
                "scopes_supported": list(self._settings.oauth_scopes_tuple),
                "bearer_methods_supported": ["header"],
                "resource_name": self._settings.app_name,
            }
        )
        return model.model_dump(mode="json", exclude_none=True)

    def build_authorization_server_metadata(self, base_url: str) -> dict[str, Any]:
        """Собирает RFC 8414 Authorization Server Metadata с указанием PKCE `S256` и DCR."""
        base = base_url.rstrip("/")
        model = OAuthMetadata.model_validate(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "scopes_supported": list(self._settings.oauth_scopes_tuple),
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "code_challenge_methods_supported": [PKCE_METHOD_S256],
            }
        )
        return model.model_dump(mode="json", exclude_none=True)

    async def register_client(self, req: DynamicClientRegisterRequest) -> dict[str, Any]:
        """Регистрирует динамического OAuth-клиента (RFC 7591) с валидацией redirect_uris."""
        repo = self._require_repo()

        if not req.redirect_uris:
            raise OAuthError(
                "invalid_redirect_uri",
                "At least one redirect_uri is required",
                status_code=400,
            )
        validated_uris = [validate_redirect_uri(uri) for uri in req.redirect_uris]

        grant_types = list(req.grant_types or ["authorization_code", "refresh_token"])
        if not grant_types or any(g not in SUPPORTED_GRANT_TYPES for g in grant_types):
            raise OAuthError(
                "invalid_client_metadata",
                "Unsupported grant_types requested",
                status_code=400,
            )
        if "authorization_code" not in grant_types:
            raise OAuthError(
                "invalid_client_metadata",
                "grant_types must include authorization_code",
                status_code=400,
            )

        response_types = list(req.response_types or ["code"])
        if response_types != ["code"]:
            raise OAuthError(
                "invalid_client_metadata",
                "Only response_types=['code'] is supported",
                status_code=400,
            )

        auth_method = req.token_endpoint_auth_method or "none"
        if auth_method not in SUPPORTED_AUTH_METHODS:
            raise OAuthError(
                "invalid_client_metadata",
                f"Unsupported token_endpoint_auth_method: {auth_method}",
                status_code=400,
            )

        allowed_server_scopes = self._settings.oauth_scopes_tuple
        if req.scope and req.scope.strip():
            requested_scopes = [item.strip() for item in req.scope.split() if item.strip()]
            invalid = [item for item in requested_scopes if item not in allowed_server_scopes]
            if invalid:
                raise OAuthError(
                    "invalid_scope",
                    f"Unsupported scopes requested: {' '.join(invalid)}",
                    status_code=400,
                )
            scopes = list(dict.fromkeys(requested_scopes))
        else:
            scopes = list(allowed_server_scopes)

        client_id = f"mcp_{secrets.token_hex(16)}"
        client_name = (req.client_name or "").strip() or client_id
        raw_secret: str | None = None
        secret_hash = ""
        secret_expires_at: int | None = None
        if auth_method == "client_secret_post":
            raw_secret = secrets.token_urlsafe(32)
            secret_hash = hash_opaque_token(raw_secret)
            secret_expires_at = 0

        await repo.create_client(
            client_id=client_id,
            client_name=client_name,
            client_secret_hash=secret_hash,
            redirect_uris=validated_uris,
            grant_types=grant_types,
            response_types=response_types,
            token_endpoint_auth_method=auth_method,
            scopes=scopes,
        )

        client_info = OAuthClientInformationFull.model_validate(
            {
                "client_id": client_id,
                "client_secret": raw_secret,
                "client_id_issued_at": int(datetime.now(UTC).timestamp()),
                "client_secret_expires_at": secret_expires_at,
                "client_name": client_name,
                "redirect_uris": validated_uris,
                "grant_types": grant_types,
                "response_types": response_types,
                "token_endpoint_auth_method": auth_method,
                "scope": " ".join(scopes),
            }
        )
        return client_info.model_dump(mode="json", exclude_none=True)

    async def validate_authorize_params(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        response_type: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str = "",
        state: str = "",
        resource: str = "",
    ) -> ValidatedAuthorizeParams:
        """Проверяет клиент, точное совпадение `redirect_uri`, PKCE `S256` и список scope."""
        repo = self._require_repo()

        if response_type != "code":
            raise OAuthError(
                "unsupported_response_type",
                "Only response_type=code is supported",
                status_code=400,
            )

        clean_client_id = client_id.strip()
        if not clean_client_id:
            raise OAuthError("invalid_client", "client_id is required", status_code=400)

        client = await repo.get_client(clean_client_id)
        if client is None:
            raise OAuthError("invalid_client", "Unknown OAuth client_id", status_code=400)

        registered_uris = list(client.get("redirect_uris") or ())
        clean_redirect_uri = redirect_uri.strip()
        if not clean_redirect_uri or clean_redirect_uri not in registered_uris:
            raise OAuthError(
                "invalid_redirect_uri",
                "redirect_uri does not match any registered client redirect_uri",
                status_code=400,
            )

        if code_challenge_method != PKCE_METHOD_S256:
            raise OAuthError(
                "invalid_request",
                "PKCE code_challenge_method must be S256",
                status_code=400,
            )
        clean_challenge = code_challenge.strip()
        if not clean_challenge or PKCE_CHALLENGE_REGEX.fullmatch(clean_challenge) is None:
            raise OAuthError(
                "invalid_request",
                "Valid S256 code_challenge is required",
                status_code=400,
            )

        allowed_server_scopes = self._settings.oauth_scopes_tuple
        client_scopes = tuple(client.get("scopes") or allowed_server_scopes)
        if scope.strip():
            requested = [item.strip() for item in scope.split() if item.strip()]
            invalid = [
                item
                for item in requested
                if item not in allowed_server_scopes or item not in client_scopes
            ]
            if invalid:
                raise OAuthError(
                    "invalid_scope",
                    f"Requested scope is not permitted: {' '.join(invalid)}",
                    status_code=400,
                )
            resolved_scopes = tuple(dict.fromkeys(requested))
        else:
            resolved_scopes = tuple(item for item in client_scopes if item in allowed_server_scopes)

        return ValidatedAuthorizeParams(
            client_id=clean_client_id,
            client_name=str(client.get("client_name") or clean_client_id),
            redirect_uri=clean_redirect_uri,
            code_challenge=clean_challenge,
            scopes=resolved_scopes,
            state=state,
            resource=resource.strip(),
        )

    async def create_authorization_code(
        self,
        *,
        params: ValidatedAuthorizeParams,
        tenant_id: str,
        user_id: str,
    ) -> str:
        """Создаёт и сохраняет одноразовый `authorization_code` (в БД попадает только SHA-256)."""
        repo = self._require_repo()
        raw_code = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(seconds=self._settings.auth_code_ttl_seconds)
        await repo.save_token(
            token_hash=hash_opaque_token(raw_code),
            token_type=OAuthTokenType.AUTH_CODE,
            tenant_id=tenant_id,
            user_id=user_id,
            client_id=params.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            resource=params.resource,
            scopes=list(params.scopes),
            expires_at=expires_at,
        )
        return raw_code

    @staticmethod
    def _verify_client_secret(client: Mapping[str, Any], client_secret: str | None) -> None:
        """Проверяет секрет confidential-клиента через constant-time `hmac.compare_digest`."""
        auth_method = str(client.get("token_endpoint_auth_method") or "none")
        if auth_method == "none":
            return
        expected_hash = str(client.get("client_secret_hash") or "")
        if not client_secret or not expected_hash:
            raise OAuthError("invalid_client", "Client authentication failed", status_code=401)
        provided_hash = hash_opaque_token(client_secret)
        if not hmac.compare_digest(provided_hash, expected_hash):
            raise OAuthError("invalid_client", "Client authentication failed", status_code=401)

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        code_verifier: str,
        redirect_uri: str = "",
        client_secret: str | None = None,
        base_url: str = "",
    ) -> OAuthTokenResponse:
        """Обменивает одноразовый `authorization_code` + PKCE `code_verifier` на JWT и refresh_token."""
        repo = self._require_repo()
        clean_code = code.strip()
        clean_client_id = client_id.strip()
        clean_verifier = code_verifier.strip()
        if not clean_code or not clean_client_id or not clean_verifier:
            raise OAuthError(
                "invalid_request",
                "code, client_id, and code_verifier are required",
                status_code=400,
            )

        client = await repo.get_client(clean_client_id)
        if client is None:
            raise OAuthError("invalid_client", "Unknown client_id", status_code=401)
        self._verify_client_secret(client, client_secret)

        code_hash = hash_opaque_token(clean_code)
        row = await repo.consume_token(token_hash=code_hash, token_type=OAuthTokenType.AUTH_CODE)
        if row is None:
            existing = await repo.get_token_status(
                token_hash=code_hash,
                token_type=OAuthTokenType.AUTH_CODE,
            )
            if existing is not None and existing.get("revoked_at") is not None:
                logger.warning(
                    "OAuth authorization_code replay detected for client_id=%s",
                    existing.get("client_id"),
                )
                await repo.revoke_user_client_tokens(
                    client_id=str(existing["client_id"]),
                    user_id=str(existing["user_id"]),
                )
                raise OAuthError(
                    "invalid_grant",
                    "Authorization code has already been used",
                    status_code=400,
                )
            raise OAuthError(
                "invalid_grant",
                "Authorization code is invalid or expired",
                status_code=400,
            )

        if str(row["client_id"]) != clean_client_id:
            raise OAuthError("invalid_grant", "Authorization code client_id mismatch", status_code=400)

        stored_redirect_uri = str(row.get("redirect_uri") or "")
        if stored_redirect_uri and redirect_uri.strip() != stored_redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri mismatch", status_code=400)

        expected_challenge = str(row.get("code_challenge") or "")
        if not verify_pkce_s256(clean_verifier, expected_challenge):
            raise OAuthError("invalid_grant", "PKCE code_verifier verification failed", status_code=400)

        scopes = tuple(str(item) for item in (row.get("scopes") or ()))
        auth_ctx = AuthContext(
            tenant_id=str(row["tenant_id"]),
            user_id=str(row["user_id"]),
            client_id=clean_client_id,
            scopes=scopes,
            auth_mode=AuthMode.OAUTH,
        )
        issuer = base_url.rstrip("/") or f"http://127.0.0.1:{self._settings.port}"
        resource = str(row.get("resource") or "").strip() or f"{issuer}{MCP_RESOURCE_PATH}"
        access_token, expires_in = self._jwt.issue_access_token(
            auth_context=auth_ctx,
            issuer=issuer,
            resource=resource,
        )

        raw_refresh = secrets.token_urlsafe(48)
        refresh_expires = datetime.now(UTC) + timedelta(
            seconds=self._settings.refresh_token_ttl_seconds
        )
        await repo.save_token(
            token_hash=hash_opaque_token(raw_refresh),
            token_type=OAuthTokenType.REFRESH,
            tenant_id=auth_ctx.tenant_id,
            user_id=auth_ctx.user_id,
            client_id=auth_ctx.client_id,
            code_challenge="",
            redirect_uri=stored_redirect_uri,
            resource=resource,
            scopes=list(scopes),
            expires_at=refresh_expires,
        )
        return OAuthTokenResponse(
            access_token=access_token,
            token_type="Bearer",
            expires_in=expires_in,
            refresh_token=raw_refresh,
            scope=" ".join(scopes),
        )

    async def exchange_refresh_token(
        self,
        *,
        refresh_token: str,
        client_id: str,
        scope: str | None = None,
        client_secret: str | None = None,
        base_url: str = "",
    ) -> OAuthTokenResponse:
        """Выполняет одноразовую ротацию `refresh_token` и выпуск свежего JWT `access_token`."""
        repo = self._require_repo()
        clean_refresh = refresh_token.strip()
        clean_client_id = client_id.strip()
        if not clean_refresh or not clean_client_id:
            raise OAuthError(
                "invalid_request",
                "refresh_token and client_id are required",
                status_code=400,
            )

        client = await repo.get_client(clean_client_id)
        if client is None:
            raise OAuthError("invalid_client", "Unknown client_id", status_code=401)
        self._verify_client_secret(client, client_secret)

        refresh_hash = hash_opaque_token(clean_refresh)
        row = await repo.consume_token(token_hash=refresh_hash, token_type=OAuthTokenType.REFRESH)
        if row is None:
            existing = await repo.get_token_status(
                token_hash=refresh_hash,
                token_type=OAuthTokenType.REFRESH,
            )
            if existing is not None and existing.get("revoked_at") is not None:
                logger.warning(
                    "OAuth refresh_token replay detected for client_id=%s",
                    existing.get("client_id"),
                )
                await repo.revoke_user_client_tokens(
                    client_id=str(existing["client_id"]),
                    user_id=str(existing["user_id"]),
                )
                raise OAuthError(
                    "invalid_grant",
                    "Refresh token replay detected; session revoked",
                    status_code=400,
                )
            raise OAuthError(
                "invalid_grant",
                "Refresh token is invalid or expired",
                status_code=400,
            )

        if str(row["client_id"]) != clean_client_id:
            raise OAuthError("invalid_grant", "Refresh token client_id mismatch", status_code=400)

        granted_scopes = tuple(str(item) for item in (row.get("scopes") or ()))
        if scope and scope.strip():
            requested = [item.strip() for item in scope.split() if item.strip()]
            invalid = [item for item in requested if item not in granted_scopes]
            if invalid:
                raise OAuthError(
                    "invalid_scope",
                    "Requested scope exceeds original grant",
                    status_code=400,
                )
            effective_scopes = tuple(dict.fromkeys(requested))
        else:
            effective_scopes = granted_scopes

        auth_ctx = AuthContext(
            tenant_id=str(row["tenant_id"]),
            user_id=str(row["user_id"]),
            client_id=clean_client_id,
            scopes=effective_scopes,
            auth_mode=AuthMode.OAUTH,
        )
        issuer = base_url.rstrip("/") or f"http://127.0.0.1:{self._settings.port}"
        resource = str(row.get("resource") or "").strip() or f"{issuer}{MCP_RESOURCE_PATH}"
        access_token, expires_in = self._jwt.issue_access_token(
            auth_context=auth_ctx,
            issuer=issuer,
            resource=resource,
        )

        new_refresh = secrets.token_urlsafe(48)
        refresh_expires = datetime.now(UTC) + timedelta(
            seconds=self._settings.refresh_token_ttl_seconds
        )
        await repo.save_token(
            token_hash=hash_opaque_token(new_refresh),
            token_type=OAuthTokenType.REFRESH,
            tenant_id=auth_ctx.tenant_id,
            user_id=auth_ctx.user_id,
            client_id=auth_ctx.client_id,
            code_challenge="",
            redirect_uri=str(row.get("redirect_uri") or ""),
            resource=resource,
            scopes=list(effective_scopes),
            expires_at=refresh_expires,
        )
        return OAuthTokenResponse(
            access_token=access_token,
            token_type="Bearer",
            expires_in=expires_in,
            refresh_token=new_refresh,
            scope=" ".join(effective_scopes),
        )


__all__ = [
    "CONSUME_OAUTH_TOKEN_SQL",
    "INSERT_OAUTH_CLIENT_SQL",
    "INSERT_OAUTH_TOKEN_SQL",
    "LOOPBACK_REDIRECT_HOSTS",
    "MCP_RESOURCE_PATH",
    "PKCE_CHALLENGE_REGEX",
    "REVOKE_USER_CLIENT_TOKENS_SQL",
    "SELECT_OAUTH_CLIENT_SQL",
    "SELECT_OAUTH_TOKEN_STATUS_SQL",
    "SUPPORTED_AUTH_METHODS",
    "SUPPORTED_GRANT_TYPES",
    "SUPPORTED_RESPONSE_TYPES",
    "OAuthRepository",
    "OAuthService",
    "ValidatedAuthorizeParams",
    "validate_redirect_uri",
]
