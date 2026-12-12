"""Сервис криптографической подписи JWT (HS256) и верификации PKCE S256 (OAuth 2.1 / RFC 7636).

Инкапсулирует:
- Хэширование одноразовых authorization_code и refresh_token (SHA-256) перед записью в PostgreSQL.
- Вычисление и constant-time проверку `code_challenge` методом S256.
- Выпуск и верификацию JWT `access_token` через `PyJWT` с защитой от слабого секрета в prod.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from typing import Any

import jwt
from jwt import InvalidTokenError

from src.core.auth.models import AuthContext, OAuthError
from src.core.config import CoreSettings
from src.core.enums import AuthMode

# Константы спецификации PKCE (RFC 7636 §4.1-4.2) и JWT claim `token_use`.
PKCE_VERIFIER_MIN_LEN: int = 43
PKCE_VERIFIER_MAX_LEN: int = 128
PKCE_VERIFIER_REGEX: re.Pattern[str] = re.compile(r"^[A-Za-z0-9\-._~]+$")
PKCE_METHOD_S256: str = "S256"
JWT_TOKEN_USE_ACCESS: str = "access"
ALLOWED_JWT_ALGORITHMS: frozenset[str] = frozenset({"HS256", "HS384", "HS512"})


def hash_opaque_token(raw_token: str) -> str:
    """Возвращает детерминированный SHA-256 hex-дайджест непрозрачного токена или секрета."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def compute_pkce_s256_challenge(code_verifier: str) -> str:
    """Вычисляет base64url(SHA-256(code_verifier)) без padding `=` по RFC 7636 §4.2."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_pkce_s256(code_verifier: str, expected_challenge: str) -> bool:
    """Проверяет PKCE S256 verifier по длине, алфавиту и constant-time сравнению."""
    if not code_verifier or not expected_challenge:
        return False
    if not (PKCE_VERIFIER_MIN_LEN <= len(code_verifier) <= PKCE_VERIFIER_MAX_LEN):
        return False
    if PKCE_VERIFIER_REGEX.fullmatch(code_verifier) is None:
        return False
    computed = compute_pkce_s256_challenge(code_verifier)
    return hmac.compare_digest(computed, expected_challenge)


class JWTService:
    """Менеджер выпуска и верификации JWT `access_token` для MCP OAuth 2.1."""

    def __init__(self, settings: CoreSettings) -> None:
        self._settings: CoreSettings = settings

    def _signing_secret(self) -> str:
        """Возвращает секрет подписи, блокируя небезопасный дефолтный ключ в `AUTH_MODE=oauth`."""
        self._settings.ensure_oauth_secret_valid()
        if self._settings.jwt_algorithm not in ALLOWED_JWT_ALGORITHMS:
            raise ValueError(
                f"Unsupported JWT signing algorithm '{self._settings.jwt_algorithm}'. "
                f"Allowed: {sorted(ALLOWED_JWT_ALGORITHMS)}"
            )
        return self._settings.jwt_secret

    def issue_access_token(
        self,
        *,
        auth_context: AuthContext,
        issuer: str,
        resource: str = "",
    ) -> tuple[str, int]:
        """Выпускает подписанный JWT access_token и возвращает пару `(token, ttl_seconds)`."""
        secret = self._signing_secret()
        now = int(time.time())
        ttl = self._settings.access_token_ttl_seconds
        exp = now + ttl
        payload: dict[str, Any] = {
            "sub": auth_context.user_id,
            "tenant_id": auth_context.tenant_id,
            "client_id": auth_context.client_id,
            "scope": " ".join(auth_context.scopes),
            "auth_mode": str(auth_context.auth_mode),
            "token_use": JWT_TOKEN_USE_ACCESS,
            "iss": issuer,
            "iat": now,
            "exp": exp,
            "jti": secrets.token_hex(16),
        }
        if resource:
            payload["aud"] = resource
        encoded = jwt.encode(payload, secret, algorithm=self._settings.jwt_algorithm)
        return encoded, ttl

    def verify_access_token(
        self,
        token: str,
        *,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
    ) -> AuthContext:
        """Декодирует и проверяет JWT access_token, возвращая `AuthContext` с `tenant_id`."""
        secret = self._signing_secret()
        try:
            payload = jwt.decode(
                token,
                secret,
                algorithms=[self._settings.jwt_algorithm],
                audience=expected_audience,
                options={
                    "require": ["exp", "sub", "tenant_id", "client_id"],
                    "verify_aud": bool(expected_audience),
                },
            )
        except InvalidTokenError as exc:
            raise OAuthError(
                "invalid_token",
                "Access token is invalid or expired",
                status_code=401,
            ) from exc

        if payload.get("token_use") != JWT_TOKEN_USE_ACCESS:
            raise OAuthError(
                "invalid_token",
                "Access token has invalid token_use claim",
                status_code=401,
            )
        if expected_issuer is not None and payload.get("iss") != expected_issuer:
            raise OAuthError(
                "invalid_token",
                "Access token issuer mismatch",
                status_code=401,
            )

        tenant_id = str(payload.get("tenant_id", "")).strip()
        user_id = str(payload.get("sub", "")).strip()
        client_id = str(payload.get("client_id", "")).strip()
        if not tenant_id or not user_id or not client_id:
            raise OAuthError(
                "invalid_token",
                "Access token is missing required identity claims",
                status_code=401,
            )

        raw_scope = str(payload.get("scope", "")).strip()
        scopes = tuple(raw_scope.split()) if raw_scope else ()
        return AuthContext(
            tenant_id=tenant_id,
            user_id=user_id,
            client_id=client_id,
            scopes=scopes,
            auth_mode=AuthMode.OAUTH,
        )


__all__ = [
    "ALLOWED_JWT_ALGORITHMS",
    "JWT_TOKEN_USE_ACCESS",
    "PKCE_METHOD_S256",
    "PKCE_VERIFIER_MAX_LEN",
    "PKCE_VERIFIER_MIN_LEN",
    "PKCE_VERIFIER_REGEX",
    "JWTService",
    "compute_pkce_s256_challenge",
    "hash_opaque_token",
    "verify_pkce_s256",
]
