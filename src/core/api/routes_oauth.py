"""HTTP-маршрутизатор OAuth 2.1, Discovery (RFC 9728 / RFC 8414) и DCR (RFC 7591).

Реализует конечные точки для облачной аутентификации MCP-клиентов:
- `GET /.well-known/oauth-protected-resource` и `/mcp` (RFC 9728).
- `GET /.well-known/oauth-authorization-server` (RFC 8414).
- `POST /oauth/register` (RFC 7591 Dynamic Client Registration).
- `GET/POST /oauth/authorize` (страница согласия без внешнего JS/CDN + выдача PKCE code).
- `POST /oauth/token` (обмен `authorization_code` и ротация `refresh_token`).
"""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from src.core.auth.middleware import TENANT_ID_PATTERN, resolve_request_base_url
from src.core.auth.models import (
    DynamicClientRegisterRequest,
    OAuthError,
    OAuthErrorResponse,
)
from src.core.auth.oauth_provider import OAuthService
from src.core.config import CoreSettings, get_settings
from src.core.db.postgres import PostgresDatabase

oauth_router = APIRouter(tags=["oauth"])

DEFAULT_AUTHORIZE_USER_ID: str = "local-user"
NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


def _resolve_oauth_deps(request: Request) -> tuple[CoreSettings, PostgresDatabase | None]:
    """Извлекает актуальные `settings` и `db` из `app.state` с фолбэком на `get_settings()`."""
    app_state = getattr(request.app, "state", None)
    settings: CoreSettings = getattr(app_state, "settings", None) or get_settings()
    db: PostgresDatabase | None = getattr(app_state, "db", None)
    return settings, db


def _build_oauth_service(request: Request) -> tuple[OAuthService, CoreSettings, str]:
    """Конструирует `OAuthService` и вычисляет канонический `base_url` текущего запроса."""
    settings, db = _resolve_oauth_deps(request)
    base_url = resolve_request_base_url(request, settings)
    return OAuthService(settings=settings, db=db), settings, base_url


def _oauth_error_response(exc: OAuthError) -> JSONResponse:
    """Формирует RFC 6749 §5.2 JSON-ответ об ошибке с запретом кэширования."""
    return JSONResponse(
        status_code=exc.status_code,
        content=OAuthErrorResponse(error=exc.code, error_description=exc.description).model_dump(),
        headers=NO_STORE_HEADERS,
    )


def _merge_redirect_query(redirect_uri: str, params: dict[str, str]) -> str:
    """Безопасно добавляет query-параметры к проверенному `redirect_uri` через `urllib.parse`."""
    parts = urlsplit(redirect_uri)
    existing = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in params
    ]
    for key, value in params.items():
        if value != "":
            existing.append((key, value))
    new_query = urlencode(existing)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))


async def _parse_form_or_json_body(request: Request) -> dict[str, Any]:
    """Читает тело запроса как `application/json` или `application/x-www-form-urlencoded`."""
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            payload = await request.json()
        except ValueError as exc:
            raise OAuthError("invalid_request", "Malformed JSON request body", status_code=400) from exc
        if not isinstance(payload, dict):
            raise OAuthError("invalid_request", "JSON body must be an object", status_code=400)
        return payload

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    if not raw_body.strip():
        return {}
    if raw_body.lstrip().startswith("{"):
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise OAuthError("invalid_request", "Malformed JSON request body", status_code=400) from exc
        if not isinstance(parsed, dict):
            raise OAuthError("invalid_request", "JSON body must be an object", status_code=400)
        return parsed
    return {key: value for key, value in parse_qsl(raw_body, keep_blank_values=True)}


def _render_consent_html(
    *,
    client_name: str,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    response_type: str,
    scopes: tuple[str, ...],
    state: str,
    resource: str,
    default_tenant_id: str,
) -> str:
    """Генерирует минималистичную HTML-страницу согласия OAuth без внешнего JS/CDN."""
    esc_client_name = html.escape(client_name, quote=True)
    esc_client_id = html.escape(client_id, quote=True)
    esc_redirect_uri = html.escape(redirect_uri, quote=True)
    esc_challenge = html.escape(code_challenge, quote=True)
    esc_method = html.escape(code_challenge_method, quote=True)
    esc_response_type = html.escape(response_type, quote=True)
    esc_scopes = html.escape(" ".join(scopes), quote=True)
    esc_state = html.escape(state, quote=True)
    esc_resource = html.escape(resource, quote=True)
    esc_default_tenant = html.escape(default_tenant_id, quote=True)
    esc_default_user = html.escape(DEFAULT_AUTHORIZE_USER_ID, quote=True)

    scope_items = "".join(f"<li><code>{html.escape(item, quote=True)}</code></li>" for item in scopes)
    if not scope_items:
        scope_items = "<li><em>No explicit scopes requested</em></li>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Authorize MCP Client</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 2rem; }}
    .card {{ max-width: 480px; margin: 2rem auto; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 1.5rem; }}
    h1 {{ font-size: 1.25rem; margin-top: 0; }}
    label {{ display: block; margin-top: 0.75rem; font-size: 0.875rem; color: #94a3b8; }}
    input[type="text"] {{ width: 100%; box-sizing: border-box; padding: 0.5rem; margin-top: 0.25rem; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; }}
    .actions {{ display: flex; gap: 0.75rem; margin-top: 1.25rem; }}
    button {{ flex: 1; padding: 0.65rem 1rem; border-radius: 8px; border: none; font-weight: 600; cursor: pointer; }}
    .approve {{ background: #2563eb; color: #ffffff; }}
    .deny {{ background: #334155; color: #e2e8f0; }}
    .meta {{ font-size: 0.8rem; color: #94a3b8; word-break: break-all; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Authorize {esc_client_name}</h1>
    <p class="meta">Client ID: <code>{esc_client_id}</code></p>
    <p class="meta">Redirect URI: <code>{esc_redirect_uri}</code></p>
    <p>Requested permissions:</p>
    <ul>{scope_items}</ul>
    <form method="post" action="/oauth/authorize">
      <input type="hidden" name="client_id" value="{esc_client_id}" />
      <input type="hidden" name="redirect_uri" value="{esc_redirect_uri}" />
      <input type="hidden" name="response_type" value="{esc_response_type}" />
      <input type="hidden" name="code_challenge" value="{esc_challenge}" />
      <input type="hidden" name="code_challenge_method" value="{esc_method}" />
      <input type="hidden" name="scope" value="{esc_scopes}" />
      <input type="hidden" name="state" value="{esc_state}" />
      <input type="hidden" name="resource" value="{esc_resource}" />
      <label for="tenant_id">Tenant ID</label>
      <input id="tenant_id" type="text" name="tenant_id" value="{esc_default_tenant}" required />
      <label for="user_id">User ID</label>
      <input id="user_id" type="text" name="user_id" value="{esc_default_user}" required />
      <div class="actions">
        <button class="approve" type="submit" name="action" value="approve">Approve</button>
        <button class="deny" type="submit" name="action" value="deny">Deny</button>
      </div>
    </form>
  </div>
</body>
</html>"""


@oauth_router.get("/.well-known/oauth-protected-resource")
@oauth_router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
    """RFC 9728 Protected Resource Metadata для автоматического discovery MCP-клиентами."""
    service, _, base_url = _build_oauth_service(request)
    return JSONResponse(content=service.build_protected_resource_metadata(base_url))


@oauth_router.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
    """RFC 8414 Authorization Server Metadata (endpoints, PKCE S256, DCR)."""
    service, _, base_url = _build_oauth_service(request)
    return JSONResponse(content=service.build_authorization_server_metadata(base_url))


@oauth_router.post("/oauth/register")
async def oauth_register_client(request: Request) -> JSONResponse:
    """RFC 7591 Dynamic Client Registration (регистрация PKCE-клиентов)."""
    service, _, _ = _build_oauth_service(request)
    try:
        raw_body = await _parse_form_or_json_body(request)
        req = DynamicClientRegisterRequest.model_validate(raw_body)
        created = await service.register_client(req)
        return JSONResponse(status_code=201, content=created, headers=NO_STORE_HEADERS)
    except ValidationError as exc:
        return _oauth_error_response(
            OAuthError("invalid_client_metadata", f"Invalid client metadata: {exc}", status_code=400)
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)


@oauth_router.get("/oauth/authorize", response_model=None)
async def oauth_authorize_get(
    request: Request,
    client_id: str = Query(default=""),
    redirect_uri: str = Query(default=""),
    response_type: str = Query(default=""),
    code_challenge: str = Query(default=""),
    code_challenge_method: str = Query(default=""),
    state: str = Query(default=""),
    scope: str = Query(default=""),
    resource: str = Query(default=""),
) -> HTMLResponse | JSONResponse:
    """Проверяет PKCE/клиентские параметры и отображает HTML-форму согласия OAuth 2.1."""
    service, settings, _ = _build_oauth_service(request)
    try:
        validated = await service.validate_authorize_params(
            client_id=client_id,
            redirect_uri=redirect_uri,
            response_type=response_type,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            state=state,
            resource=resource,
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)

    page = _render_consent_html(
        client_name=validated.client_name,
        client_id=validated.client_id,
        redirect_uri=validated.redirect_uri,
        code_challenge=validated.code_challenge,
        code_challenge_method=code_challenge_method,
        response_type=response_type,
        scopes=validated.scopes,
        state=validated.state,
        resource=validated.resource,
        default_tenant_id=settings.default_tenant_id,
    )
    return HTMLResponse(content=page, status_code=200, headers=NO_STORE_HEADERS)


@oauth_router.post("/oauth/authorize", response_model=None)
async def oauth_authorize_post(request: Request) -> RedirectResponse | JSONResponse:
    """Обрабатывает подтверждение/отклонение согласия и выполняет `302` редирект с `code`."""
    service, settings, _ = _build_oauth_service(request)
    try:
        body = await _parse_form_or_json_body(request)
        validated = await service.validate_authorize_params(
            client_id=str(body.get("client_id", "")),
            redirect_uri=str(body.get("redirect_uri", "")),
            response_type=str(body.get("response_type", "code")),
            code_challenge=str(body.get("code_challenge", "")),
            code_challenge_method=str(body.get("code_challenge_method", "")),
            scope=str(body.get("scope", "")),
            state=str(body.get("state", "")),
            resource=str(body.get("resource", "")),
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)

    action = str(body.get("action", "approve")).strip().lower()
    if action not in {"approve", "deny"}:
        return _oauth_error_response(
            OAuthError("invalid_request", "action must be 'approve' or 'deny'", status_code=400)
        )
    if action == "deny":
        denied_url = _merge_redirect_query(
            validated.redirect_uri,
            {"error": "access_denied", "state": validated.state},
        )
        return RedirectResponse(url=denied_url, status_code=302, headers=NO_STORE_HEADERS)

    tenant_id = str(body.get("tenant_id") or settings.default_tenant_id).strip()
    user_id = str(body.get("user_id") or DEFAULT_AUTHORIZE_USER_ID).strip()
    if TENANT_ID_PATTERN.fullmatch(tenant_id) is None:
        return _oauth_error_response(
            OAuthError("invalid_request", "Invalid tenant_id format", status_code=400)
        )
    if TENANT_ID_PATTERN.fullmatch(user_id) is None:
        return _oauth_error_response(
            OAuthError("invalid_request", "Invalid user_id format", status_code=400)
        )

    try:
        code = await service.create_authorization_code(
            params=validated,
            tenant_id=tenant_id,
            user_id=user_id,
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)

    callback_url = _merge_redirect_query(
        validated.redirect_uri,
        {"code": code, "state": validated.state},
    )
    return RedirectResponse(url=callback_url, status_code=302, headers=NO_STORE_HEADERS)


@oauth_router.post("/oauth/token")
async def oauth_token(request: Request) -> JSONResponse:
    """Выпускает и ротирует токены OAuth 2.1 (`authorization_code` + PKCE, `refresh_token`)."""
    service, _, base_url = _build_oauth_service(request)
    try:
        body = await _parse_form_or_json_body(request)
        grant_type = str(body.get("grant_type", "")).strip()
        if grant_type == "authorization_code":
            token_resp = await service.exchange_authorization_code(
                code=str(body.get("code", "")),
                client_id=str(body.get("client_id", "")),
                code_verifier=str(body.get("code_verifier", "")),
                redirect_uri=str(body.get("redirect_uri", "")),
                client_secret=(
                    str(body["client_secret"]) if body.get("client_secret") is not None else None
                ),
                base_url=base_url,
            )
        elif grant_type == "refresh_token":
            token_resp = await service.exchange_refresh_token(
                refresh_token=str(body.get("refresh_token", "")),
                client_id=str(body.get("client_id", "")),
                scope=str(body["scope"]) if body.get("scope") is not None else None,
                client_secret=(
                    str(body["client_secret"]) if body.get("client_secret") is not None else None
                ),
                base_url=base_url,
            )
        else:
            raise OAuthError(
                "unsupported_grant_type",
                "grant_type must be authorization_code or refresh_token",
                status_code=400,
            )
        return JSONResponse(
            status_code=200,
            content=token_resp.model_dump(exclude_none=True),
            headers=NO_STORE_HEADERS,
        )
    except OAuthError as exc:
        return _oauth_error_response(exc)


__all__ = [
    "DEFAULT_AUTHORIZE_USER_ID",
    "NO_STORE_HEADERS",
    "oauth_authorization_server_metadata",
    "oauth_authorize_get",
    "oauth_authorize_post",
    "oauth_protected_resource_metadata",
    "oauth_register_client",
    "oauth_router",
    "oauth_token",
]
