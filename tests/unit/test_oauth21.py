"""Unit-тесты OAuth 2.1, Discovery (RFC 9728/8414), DCR (RFC 7591), PKCE S256 и AuthMiddleware."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthMetadata,
    ProtectedResourceMetadata,
)

from src.core.api.routes_oauth import oauth_router
from src.core.auth import (
    CONSUME_OAUTH_TOKEN_SQL,
    INSERT_OAUTH_CLIENT_SQL,
    INSERT_OAUTH_TOKEN_SQL,
    REVOKE_USER_CLIENT_TOKENS_SQL,
    SELECT_OAUTH_CLIENT_SQL,
    SELECT_OAUTH_TOKEN_STATUS_SQL,
    AuthContext,
    AuthMiddleware,
    JWTService,
    compute_pkce_s256_challenge,
    get_current_auth_context,
    get_current_auth_context_or_none,
    resolve_auth_context_from_request,
    resolve_request_base_url,
)
from src.core.config import DEFAULT_JWT_SECRET, CoreSettings
from src.core.enums import AuthMode
from src.core.main import create_app

STRONG_TEST_JWT_SECRET = "test-oauth-jwt-secret-strong-enough-for-hs256-32bytes"


class FakeOAuthPool:
    """In-memory эмулятор asyncpg.Pool, исполняющий реальные SQL-контракты OAuthRepository."""

    def __init__(self) -> None:
        self.clients: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.executed_queries: list[str] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed_queries.append(sql)
        if sql == INSERT_OAUTH_CLIENT_SQL:
            (
                client_id,
                client_name,
                client_secret_hash,
                redirect_uris,
                grant_types,
                response_types,
                token_endpoint_auth_method,
                scopes,
            ) = args
            self.clients[client_id] = {
                "client_id": client_id,
                "client_name": client_name,
                "client_secret_hash": client_secret_hash,
                "redirect_uris": list(redirect_uris),
                "grant_types": list(grant_types),
                "response_types": list(response_types),
                "token_endpoint_auth_method": token_endpoint_auth_method,
                "scopes": list(scopes),
                "created_at": datetime.now(UTC),
            }
            return "INSERT 0 1"

        if sql == INSERT_OAUTH_TOKEN_SQL:
            (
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
            ) = args
            self.tokens[token_hash] = {
                "token_hash": token_hash,
                "token_type": token_type,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "client_id": client_id,
                "code_challenge": code_challenge,
                "redirect_uri": redirect_uri,
                "resource": resource,
                "scopes": list(scopes),
                "expires_at": expires_at,
                "revoked_at": None,
                "created_at": datetime.now(UTC),
            }
            return "INSERT 0 1"

        if sql == REVOKE_USER_CLIENT_TOKENS_SQL:
            client_id, user_id = args
            now = datetime.now(UTC)
            count = 0
            for row in self.tokens.values():
                if (
                    row["client_id"] == client_id
                    and row["user_id"] == user_id
                    and row["revoked_at"] is None
                ):
                    row["revoked_at"] = now
                    count += 1
            return f"UPDATE {count}"

        raise AssertionError(f"Unexpected SQL execute call: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.executed_queries.append(sql)
        if sql == SELECT_OAUTH_CLIENT_SQL:
            (client_id,) = args
            row = self.clients.get(client_id)
            return dict(row) if row is not None else None

        if sql == CONSUME_OAUTH_TOKEN_SQL:
            token_hash, token_type = args
            row = self.tokens.get(token_hash)
            now = datetime.now(UTC)
            if (
                row is None
                or row["token_type"] != token_type
                or row["revoked_at"] is not None
                or row["expires_at"] <= now
            ):
                return None
            row["revoked_at"] = now
            return dict(row)

        if sql == SELECT_OAUTH_TOKEN_STATUS_SQL:
            token_hash, token_type = args
            row = self.tokens.get(token_hash)
            if row is None or row["token_type"] != token_type:
                return None
            return {
                "token_hash": row["token_hash"],
                "token_type": row["token_type"],
                "tenant_id": row["tenant_id"],
                "user_id": row["user_id"],
                "client_id": row["client_id"],
                "expires_at": row["expires_at"],
                "revoked_at": row["revoked_at"],
            }

        raise AssertionError(f"Unexpected SQL fetchrow call: {sql}")


class FakeOAuthDatabase:
    """Заглушка PostgresDatabase с интерфейсом `is_connected` и `pool`."""

    def __init__(self, connected: bool = True) -> None:
        self.is_connected = connected
        self.pool = FakeOAuthPool()


def _build_oauth_test_app(*, auth_mode: AuthMode = AuthMode.OAUTH, connected_db: bool = True) -> FastAPI:
    app = FastAPI()
    settings = CoreSettings(
        auth_mode=auth_mode,
        jwt_secret=STRONG_TEST_JWT_SECRET,
        public_base_url="https://mcp.coop.example",
    )
    app.state.settings = settings
    app.state.db = FakeOAuthDatabase(connected=connected_db)
    app.include_router(oauth_router)
    app.add_middleware(AuthMiddleware)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/mcp")
    async def mcp_probe(request: Request) -> dict[str, Any]:
        req_auth = resolve_auth_context_from_request(request, settings)
        ctx_auth = get_current_auth_context()
        return {
            "request_tenant": req_auth.tenant_id,
            "ctx_tenant": ctx_auth.tenant_id,
            "user_id": ctx_auth.user_id,
            "client_id": ctx_auth.client_id,
            "scopes": list(ctx_auth.scopes),
            "auth_mode": str(ctx_auth.auth_mode),
        }

    @app.post("/api/hooks/session-start")
    async def hook_probe(request: Request) -> dict[str, str]:
        auth = resolve_auth_context_from_request(request, settings)
        return {"tenant_id": auth.tenant_id, "auth_mode": str(auth.auth_mode)}

    @app.get("/ui")
    async def ui_probe(request: Request) -> dict[str, str]:
        auth = resolve_auth_context_from_request(request, settings)
        return {"tenant_id": auth.tenant_id, "auth_mode": str(auth.auth_mode)}

    return app


def _register_public_client(
    client: TestClient,
    *,
    client_name: str = "Claude Code CLI",
    redirect_uri: str = "http://127.0.0.1:43210/callback",
) -> dict[str, Any]:
    resp = client.post(
        "/oauth/register",
        json={
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_oauth_discovery_metadata_endpoints_match_mcp_shared_schemas() -> None:
    """AC-2.1: Проверяет RFC 9728 и RFC 8414 метаданные через схемы `mcp.shared.auth`."""
    app = _build_oauth_test_app(auth_mode=AuthMode.OAUTH, connected_db=False)
    client = TestClient(app)

    for path in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        parsed = ProtectedResourceMetadata.model_validate(resp.json())
        assert str(parsed.resource) == "https://mcp.coop.example/mcp"
        assert [str(item) for item in parsed.authorization_servers] == ["https://mcp.coop.example"]
        assert parsed.bearer_methods_supported == ["header"]

    as_resp = client.get("/.well-known/oauth-authorization-server")
    assert as_resp.status_code == 200
    as_meta = OAuthMetadata.model_validate(as_resp.json())
    assert str(as_meta.issuer) == "https://mcp.coop.example"
    assert str(as_meta.authorization_endpoint) == "https://mcp.coop.example/oauth/authorize"
    assert str(as_meta.token_endpoint) == "https://mcp.coop.example/oauth/token"
    assert str(as_meta.registration_endpoint) == "https://mcp.coop.example/oauth/register"
    assert as_meta.code_challenge_methods_supported == ["S256"]


def test_dcr_rejects_unsafe_redirect_uris_and_hashes_confidential_secret() -> None:
    """Проверяет защиту DCR от Open Redirect / SSRF и SHA-256 хэширование client_secret."""
    app = _build_oauth_test_app()
    client = TestClient(app)

    for bad_uri in (
        "http://evil.com/callback",
        "javascript:alert(1)",
        "https://app.example.com/cb#fragment",
        "",
    ):
        resp = client.post(
            "/oauth/register",
            json={"client_name": "Evil", "redirect_uris": [bad_uri]},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_redirect_uri"

    conf_resp = client.post(
        "/oauth/register",
        json={
            "client_name": "Confidential Server",
            "redirect_uris": ["https://client.example.com/oauth/callback"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert conf_resp.status_code == 201
    payload = conf_resp.json()
    parsed = OAuthClientInformationFull.model_validate(payload)
    assert parsed.client_secret is not None

    stored = app.state.db.pool.clients[parsed.client_id]
    assert stored["client_secret_hash"] == hashlib.sha256(parsed.client_secret.encode("utf-8")).hexdigest()
    assert stored["client_secret_hash"] != parsed.client_secret


def test_full_pkce_s256_flow_xss_escape_and_refresh_rotation_replay_protection() -> None:
    """AC-2.2: Полный OAuth 2.1 + PKCE S256 цикл, XSS-экранирование, replay code & refresh."""
    app = _build_oauth_test_app(auth_mode=AuthMode.OAUTH)
    client = TestClient(app)

    redirect_uri = "http://127.0.0.1:43210/callback"
    xss_client_name = '<script>alert("xss")</script>'
    reg = _register_public_client(client, client_name=xss_client_name, redirect_uri=redirect_uri)
    parsed_reg = OAuthClientInformationFull.model_validate(reg)
    client_id = parsed_reg.client_id

    code_verifier = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8s9t0u1v2w3x4"
    code_challenge = compute_pkce_s256_challenge(code_verifier)
    state = 'state"><img src=x onerror=alert(1)>'

    # 1. GET /oauth/authorize — HTML consent page must escape user-controlled fields
    consent_resp = client.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read mcp:write",
            "state": state,
        },
    )
    assert consent_resp.status_code == 200
    assert "text/html" in consent_resp.headers["content-type"]
    assert "<script>alert" not in consent_resp.text
    assert "&lt;script&gt;alert" in consent_resp.text
    assert "onerror=alert(1)>" not in consent_resp.text

    # 2. Reject plain PKCE and unverified redirect_uri (must NOT redirect)
    plain_resp = client.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "plain",
        },
    )
    assert plain_resp.status_code == 400
    assert plain_resp.json()["error"] == "invalid_request"

    bad_redir_resp = client.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": "https://attacker.example/steal",
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        },
    )
    assert bad_redir_resp.status_code == 400
    assert bad_redir_resp.json()["error"] == "invalid_redirect_uri"

    # 3. POST /oauth/authorize (deny -> access_denied redirect)
    deny_resp = client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": "deny-state",
            "action": "deny",
        },
        follow_redirects=False,
    )
    assert deny_resp.status_code == 302
    deny_qs = parse_qs(urlsplit(deny_resp.headers["location"]).query)
    assert deny_qs["error"] == ["access_denied"]
    assert deny_qs["state"] == ["deny-state"]

    # 4. POST /oauth/authorize (approve -> 302 with code)
    approve_resp = client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read mcp:write",
            "state": "ok-state",
            "tenant_id": "acme-corp",
            "user_id": "vitali",
            "action": "approve",
        },
        follow_redirects=False,
    )
    assert approve_resp.status_code == 302
    auth_qs = parse_qs(urlsplit(approve_resp.headers["location"]).query)
    auth_code = auth_qs["code"][0]
    assert auth_qs["state"] == ["ok-state"]

    # Code in DB must be stored as SHA-256 hash, never plaintext
    assert auth_code not in app.state.db.pool.tokens

    # 5. Wrong code_verifier consumes single-use code and fails PKCE
    wrong_verifier_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": "wrong-verifier-value-with-minimum-43-characters-len",
        },
    )
    assert wrong_verifier_resp.status_code == 400
    assert wrong_verifier_resp.json()["error"] == "invalid_grant"

    # Replay of same consumed code also fails
    replay_code_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )
    assert replay_code_resp.status_code == 400
    assert replay_code_resp.json()["error"] == "invalid_grant"

    # 6. Fresh approve -> successful token exchange
    approve_resp_2 = client.post(
        "/oauth/authorize",
        json={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "scope": "mcp:read mcp:write",
            "tenant_id": "acme-corp",
            "user_id": "vitali",
        },
        follow_redirects=False,
    )
    assert approve_resp_2.status_code == 302
    fresh_code = parse_qs(urlsplit(approve_resp_2.headers["location"]).query)["code"][0]

    token_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": fresh_code,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )
    assert token_resp.status_code == 200
    assert token_resp.headers["cache-control"] == "no-store"
    assert token_resp.headers["pragma"] == "no-cache"
    token_data = token_resp.json()
    assert token_data["token_type"] == "Bearer"
    access_token = token_data["access_token"]
    refresh_token_1 = token_data["refresh_token"]

    # 7. Access protected /mcp endpoint using issued JWT
    mcp_resp = client.post("/mcp", headers={"Authorization": f"Bearer {access_token}"})
    assert mcp_resp.status_code == 200
    assert mcp_resp.json() == {
        "request_tenant": "acme-corp",
        "ctx_tenant": "acme-corp",
        "user_id": "vitali",
        "client_id": client_id,
        "scopes": ["mcp:read", "mcp:write"],
        "auth_mode": "oauth",
    }
    assert get_current_auth_context_or_none() is None

    # 8. Refresh token rotation (with scope narrowing)
    rot_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_1,
            "client_id": client_id,
            "scope": "mcp:read",
        },
    )
    assert rot_resp.status_code == 200
    rot_data = rot_resp.json()
    assert rot_data["scope"] == "mcp:read"
    refresh_token_2 = rot_data["refresh_token"]
    assert refresh_token_2 != refresh_token_1

    # 9. Replay of old refresh_token_1 -> 400 invalid_grant AND revokes refresh_token_2!
    replay_refresh = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_1,
            "client_id": client_id,
        },
    )
    assert replay_refresh.status_code == 400
    assert replay_refresh.json()["error"] == "invalid_grant"

    revoked_successor = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_2,
            "client_id": client_id,
        },
    )
    assert revoked_successor.status_code == 400
    assert revoked_successor.json()["error"] == "invalid_grant"


def test_auth_middleware_oauth_and_dev_modes() -> None:
    """AC-2.3: Проверяет Pure ASGI AuthMiddleware в `AUTH_MODE=oauth` и `AUTH_MODE=dev`."""
    oauth_app = _build_oauth_test_app(auth_mode=AuthMode.OAUTH)
    oauth_client = TestClient(oauth_app)

    assert oauth_client.get("/health").status_code == 200

    for protected in ("/mcp", "/api/hooks/session-start"):
        unauth = oauth_client.post(protected)
        assert unauth.status_code == 401
        www_auth = unauth.headers.get("www-authenticate", "")
        assert re.match(
            r'^Bearer resource_metadata="https://mcp\.coop\.example/\.well-known/oauth-protected-resource"',
            www_auth,
        )

    dev_app = _build_oauth_test_app(auth_mode=AuthMode.DEV)
    dev_client = TestClient(dev_app)

    default_resp = dev_client.post("/mcp")
    assert default_resp.status_code == 200
    assert default_resp.json()["request_tenant"] == "default"
    assert default_resp.json()["auth_mode"] == "dev"

    custom_tenant_resp = dev_client.post("/mcp", headers={"X-Tenant-ID": "acme_01"})
    assert custom_tenant_resp.status_code == 200
    assert custom_tenant_resp.json()["request_tenant"] == "acme_01"

    bad_tenant_resp = dev_client.post("/mcp", headers={"X-Tenant-ID": "bad/tenant"})
    assert bad_tenant_resp.status_code == 400
    assert bad_tenant_resp.json()["error"] == "invalid_request"

    # Expired Bearer token must still return 401 even in dev mode
    expired_jwt = jwt.encode(
        {
            "sub": "u1",
            "tenant_id": "acme",
            "client_id": "c1",
            "token_use": "access",
            "exp": int((datetime.now(UTC) - timedelta(minutes=5)).timestamp()),
        },
        STRONG_TEST_JWT_SECRET,
        algorithm="HS256",
    )
    expired_resp = dev_client.post("/mcp", headers={"Authorization": f"Bearer {expired_jwt}"})
    assert expired_resp.status_code == 401
    assert 'error="invalid_token"' in expired_resp.headers.get("www-authenticate", "")
    assert get_current_auth_context_or_none() is None


def test_oauth_503_without_postgres_and_create_app_regression() -> None:
    """Проверяет отказ 503 без БД для /oauth/* и сохранение совместимости create_app()."""
    no_db_app = _build_oauth_test_app(auth_mode=AuthMode.OAUTH, connected_db=False)
    no_db_client = TestClient(no_db_app)
    resp = no_db_client.post(
        "/oauth/register",
        json={"client_name": "NoDB", "redirect_uris": ["http://127.0.0.1:9999/cb"]},
    )
    assert resp.status_code == 503
    assert resp.json()["error"] == "temporarily_unavailable"

    # create_app() defaults to AUTH_MODE=dev and mounts oauth_router + AuthMiddleware
    prod_like_app = create_app()
    client = TestClient(prod_like_app)
    assert client.get("/health").status_code == 200
    assert client.get("/.well-known/oauth-protected-resource").status_code == 200
    assert client.get("/.well-known/oauth-authorization-server").status_code == 200

    # JWTService sanity roundtrip
    settings = CoreSettings(auth_mode=AuthMode.OAUTH, jwt_secret=STRONG_TEST_JWT_SECRET)
    jwt_svc = JWTService(settings)
    token, ttl = jwt_svc.issue_access_token(
        auth_context=AuthContext(
            tenant_id="tenant-x",
            user_id="user-x",
            client_id="client-x",
            scopes=("mcp:read",),
            auth_mode=AuthMode.OAUTH,
        ),
        issuer="https://mcp.coop.example",
    )
    assert ttl == settings.access_token_ttl_seconds
    verified = jwt_svc.verify_access_token(token, expected_issuer="https://mcp.coop.example")
    assert verified.tenant_id == "tenant-x"
    assert verified.has_scope("mcp:read")
    assert not verified.has_scope("mcp:write")


def test_oauth_security_edge_cases_issuer_audience_tenant_spoofing_and_confidential_client() -> None:
    """Проверяет строгий iss/aud, default-deny в oauth, запрет подмены X-Tenant-ID и confidential client."""
    oauth_app = _build_oauth_test_app(auth_mode=AuthMode.OAUTH)
    client = TestClient(oauth_app)
    settings = oauth_app.state.settings
    jwt_svc = JWTService(settings)

    # 1. Default-deny in AUTH_MODE=oauth: non-public /ui must return 401 even with X-Tenant-ID
    ui_unauth = client.get("/ui", headers={"X-Tenant-ID": "spoofed-tenant"})
    assert ui_unauth.status_code == 401
    assert "resource_metadata=" in ui_unauth.headers.get("www-authenticate", "")

    # 2. Valid JWT in AUTH_MODE=oauth must ignore X-Tenant-ID header (no tenant spoofing)
    valid_ctx = AuthContext(
        tenant_id="tenant-real",
        user_id="alice",
        client_id="client-1",
        scopes=("mcp:read",),
        auth_mode=AuthMode.OAUTH,
    )
    valid_token, _ = jwt_svc.issue_access_token(
        auth_context=valid_ctx,
        issuer="https://mcp.coop.example",
        resource="https://mcp.coop.example/mcp",
    )
    spoof_resp = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {valid_token}",
            "X-Tenant-ID": "tenant-evil",
        },
    )
    assert spoof_resp.status_code == 200
    assert spoof_resp.json()["request_tenant"] == "tenant-real"
    assert spoof_resp.json()["ctx_tenant"] == "tenant-real"

    # 3. Wrong issuer or wrong audience in JWT must return 401
    wrong_iss_token, _ = jwt_svc.issue_access_token(
        auth_context=valid_ctx,
        issuer="https://other-issuer.example",
        resource="https://mcp.coop.example/mcp",
    )
    assert client.post("/mcp", headers={"Authorization": f"Bearer {wrong_iss_token}"}).status_code == 401

    wrong_aud_token, _ = jwt_svc.issue_access_token(
        auth_context=valid_ctx,
        issuer="https://mcp.coop.example",
        resource="https://other-resource.example/mcp",
    )
    assert client.post("/mcp", headers={"Authorization": f"Bearer {wrong_aud_token}"}).status_code == 401

    # 4. Confidential client requires matching client_secret on /oauth/token
    conf_reg = client.post(
        "/oauth/register",
        json={
            "client_name": "Confidential CLI",
            "redirect_uris": ["https://conf.example.com/cb"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert conf_reg.status_code == 201
    conf_data = conf_reg.json()
    conf_client_id = conf_data["client_id"]
    conf_secret = conf_data["client_secret"]
    verifier = "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4j3i2h1g0f9e8d7c6"
    challenge = compute_pkce_s256_challenge(verifier)

    # Empty code_challenge must be rejected
    empty_ch = client.get(
        "/oauth/authorize",
        params={
            "client_id": conf_client_id,
            "redirect_uri": "https://conf.example.com/cb",
            "response_type": "code",
            "code_challenge": "",
            "code_challenge_method": "S256",
        },
    )
    assert empty_ch.status_code == 400

    # Invalid action on POST /oauth/authorize must be rejected
    bad_action = client.post(
        "/oauth/authorize",
        data={
            "client_id": conf_client_id,
            "redirect_uri": "https://conf.example.com/cb",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "action": "maybe",
        },
        follow_redirects=False,
    )
    assert bad_action.status_code == 400
    assert bad_action.json()["error"] == "invalid_request"

    auth_resp = client.post(
        "/oauth/authorize",
        data={
            "client_id": conf_client_id,
            "redirect_uri": "https://conf.example.com/cb",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "tenant_id": "conf-tenant",
            "user_id": "bob",
            "action": "approve",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code == 302
    code = parse_qs(urlsplit(auth_resp.headers["location"]).query)["code"][0]

    # Wrong client_secret -> 401 invalid_client (and code is not consumed yet!)
    bad_secret_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": conf_client_id,
            "client_secret": "wrong-secret",
            "redirect_uri": "https://conf.example.com/cb",
            "code_verifier": verifier,
        },
    )
    assert bad_secret_resp.status_code == 401
    assert bad_secret_resp.json()["error"] == "invalid_client"

    # Correct client_secret -> 200 OK
    ok_secret_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": conf_client_id,
            "client_secret": conf_secret,
            "redirect_uri": "https://conf.example.com/cb",
            "code_verifier": verifier,
        },
    )
    assert ok_secret_resp.status_code == 200

    # 5. Fail-fast JWTService on default secret or disallowed algorithm
    insecure_settings = CoreSettings(auth_mode=AuthMode.OAUTH, jwt_secret=DEFAULT_JWT_SECRET)
    with pytest.raises(ValueError, match="MCP_COOP_JWT_SECRET"):
        JWTService(insecure_settings).issue_access_token(
            auth_context=valid_ctx,
            issuer="https://mcp.coop.example",
        )

    bad_alg_settings = CoreSettings(
        auth_mode=AuthMode.OAUTH,
        jwt_secret=STRONG_TEST_JWT_SECRET,
        jwt_algorithm="none",
    )
    with pytest.raises(ValueError, match="Unsupported JWT signing algorithm"):
        JWTService(bad_alg_settings).issue_access_token(
            auth_context=valid_ctx,
            issuer="https://mcp.coop.example",
        )

    # 6. Sanitization of X-Forwarded-Proto and X-Forwarded-Host in resolve_request_base_url
    unsafe_scope = {
        "type": "http",
        "scheme": "http",
        "headers": [
            (b"x-forwarded-proto", b"javascript"),
            (b"x-forwarded-host", b'evil.com", error="x'),
        ],
    }
    sanitized_base = resolve_request_base_url(unsafe_scope, CoreSettings(public_base_url=""))
    assert sanitized_base == "http://127.0.0.1:8787"
