"""FastAPI `/api/v1/auth` router, CSRF/Origin enforcement, and RBAC dependencies (OP-207)."""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from api.auth import (
    API_KEY_TOKEN_PREFIX,
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    SESSION_TOKEN_PREFIX,
    AuthenticatedPrincipal,
    IssuedSession,
    LastOwnerRemovalError,
    OAuthExchangeError,
    PlatformAuthStore,
    RolePermissionError,
    build_github_oauth_authorize_url,
    exchange_github_oauth_code,
    sanitize_relative_redirect,
)
from configs import ApiKeyScope, PlatformRole, Settings

_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class AuthStatusResponse(BaseModel):
    """Public platform auth readiness summary (never reveals secrets)."""

    enabled: bool
    oauth_configured: bool
    bootstrap_token_configured: bool


class OAuthLoginStartResponse(BaseModel):
    """Authorization redirect URL returned when starting GitHub OAuth + PKCE."""

    authorization_url: str
    state: str


class TokenLoginRequest(BaseModel):
    """Payload for self-hosted local operator bootstrap sign-in."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=512)
    login: str = Field(default="operator", min_length=1, max_length=39)


class CreateApiKeyRequest(BaseModel):
    """Payload for minting a new scoped API key."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    scopes: list[ApiKeyScope] = Field(min_length=1, max_length=16)
    expires_in_days: int | None = Field(default=90, ge=1, le=3650)


class UpdateUserRoleRequest(BaseModel):
    """Payload for workspace user role or disabled-state changes."""

    model_config = ConfigDict(extra="forbid")

    role: PlatformRole | None = None
    disabled: bool | None = None


class PlatformAuthRuntime:
    """Binds `Settings` and `PlatformAuthStore` into FastAPI auth dependencies."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: PlatformAuthStore | None = None,
        oauth_http_transport: httpx.AsyncBaseTransport | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.settings = settings
        self._store = store
        self.oauth_http_transport = oauth_http_transport
        self.env = env

    @property
    def store(self) -> PlatformAuthStore:
        if self._store is None:
            self._store = PlatformAuthStore(self.settings.resolved_platform_auth_db_path())
        return self._store

    def ensure_enabled(self) -> None:
        if not self.settings.platform_auth.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Platform authentication is disabled.",
            )

    def _verify_origin_if_present(self, request: Request) -> None:
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if not origin:
            return
        configured = set(self.settings.platform_auth.allowed_origins)
        host = (request.headers.get("host") or "").strip()
        self_origin = f"{request.url.scheme}://{host}".rstrip("/") if host else ""
        allowed = configured | ({self_origin} if self_origin else set())
        if origin not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected.",
            )

    def authenticate_request(self, request: Request) -> AuthenticatedPrincipal:
        """Authenticate a request from ``Authorization: Bearer`` or ``openrabbit_session`` cookie."""
        self.ensure_enabled()

        auth_header = request.headers.get("authorization")
        client_ua = request.headers.get("user-agent")
        _ = client_ua  # reserved for future audit extensions

        if auth_header is not None:
            parts = auth_header.strip().split(None, 1)
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid Authorization header format.",
                )
            bearer = parts[1].strip()
            principal: AuthenticatedPrincipal | None = None
            if bearer.startswith(API_KEY_TOKEN_PREFIX):
                principal = self.store.authenticate_api_key(bearer)
            elif bearer.startswith(SESSION_TOKEN_PREFIX):
                principal = self.store.authenticate_session_token(
                    bearer,
                    auth_method="bearer_session",
                )
            if principal is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid, expired, or revoked bearer credential.",
                )
            return principal

        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        principal = self.store.authenticate_session_token(
            cookie_token,
            auth_method="cookie",
        )
        if principal is None or principal.session_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, expired, or revoked session.",
            )

        if request.method.upper() not in _SAFE_HTTP_METHODS:
            self._verify_origin_if_present(request)
            csrf_header = request.headers.get(CSRF_HEADER_NAME.lower())
            if not self.store.verify_csrf_token(
                session_id=principal.session_id,
                provided_csrf=csrf_header,
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Missing or invalid {CSRF_HEADER_NAME} header.",
                )

        return principal

    def require_role(
        self,
        minimum_role: PlatformRole,
    ) -> Callable[[Request], AuthenticatedPrincipal]:
        def _dep(request: Request) -> AuthenticatedPrincipal:
            principal = self.authenticate_request(request)
            if not principal.has_role(minimum_role):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Role '{minimum_role}' or higher is required.",
                )
            return principal

        return _dep

    def require_scope(
        self,
        scope: ApiKeyScope,
    ) -> Callable[[Request], AuthenticatedPrincipal]:
        def _dep(request: Request) -> AuthenticatedPrincipal:
            principal = self.authenticate_request(request)
            if not principal.has_scope(scope):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Scope '{scope}' is required.",
                )
            return principal

        return _dep

    def set_session_cookie(self, response: Response, issued: IssuedSession) -> None:
        max_age = self.settings.platform_auth.session_ttl_hours * 3600
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=issued.raw_token,
            max_age=max_age,
            httponly=True,
            secure=self.settings.platform_auth.cookie_secure,
            samesite="lax",
            path="/",
        )

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            httponly=True,
            secure=self.settings.platform_auth.cookie_secure,
            samesite="lax",
            path="/",
        )


def _client_ip_from_request(request: Request) -> str | None:
    if request.client and request.client.host:
        return request.client.host
    return None


def _principal_payload(principal: AuthenticatedPrincipal) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "user": principal.user.to_dict(),
        "auth_method": principal.auth_method,
        "scopes": sorted(principal.scopes),
    }
    if principal.session_id is not None:
        payload["session_id"] = principal.session_id
    if principal.api_key_id is not None:
        payload["api_key_id"] = principal.api_key_id
    if principal.csrf_token is not None:
        payload["csrf_token"] = principal.csrf_token
    return payload


def build_auth_router(runtime: PlatformAuthRuntime) -> APIRouter:
    """Create the `/api/v1/auth` router bound to ``runtime``."""
    router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
    require_admin = runtime.require_scope("admin:manage")

    @router.get("/status", response_model=AuthStatusResponse)
    async def auth_status() -> AuthStatusResponse:
        client_secret = runtime.settings.resolved_github_oauth_client_secret(runtime.env)
        bootstrap_tok = runtime.settings.resolved_platform_bootstrap_token(runtime.env)
        return AuthStatusResponse(
            enabled=runtime.settings.platform_auth.enabled,
            oauth_configured=bool(
                runtime.settings.platform_auth.github_oauth_client_id and client_secret
            ),
            bootstrap_token_configured=bool(bootstrap_tok),
        )

    @router.get("/github/login", response_model=None)
    async def github_oauth_login(
        request: Request,
        redirect_to: str = "/",
        mode: Literal["json", "redirect"] = "json",
    ) -> OAuthLoginStartResponse | RedirectResponse:
        runtime.ensure_enabled()
        client_id = runtime.settings.platform_auth.github_oauth_client_id
        client_secret = runtime.settings.resolved_github_oauth_client_secret(runtime.env)
        if not client_id or not client_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GitHub OAuth is not configured.",
            )

        safe_target = sanitize_relative_redirect(redirect_to)
        state, challenge = runtime.store.create_oauth_state(redirect_after=safe_target)
        callback_url = str(request.url_for("github_oauth_callback"))
        authorize_url = build_github_oauth_authorize_url(
            client_id=client_id,
            redirect_uri=callback_url,
            state=state,
            code_challenge=challenge,
            require_org_scope=bool(runtime.settings.platform_auth.allowed_github_orgs),
        )
        if mode == "redirect":
            return RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)
        return OAuthLoginStartResponse(authorization_url=authorize_url, state=state)

    @router.get("/github/callback", name="github_oauth_callback", response_model=None)
    async def github_oauth_callback(
        request: Request,
        response: Response,
        code: str | None = None,
        state: str | None = None,
        mode: Literal["json", "redirect"] = "json",
    ) -> dict[str, Any] | RedirectResponse:
        runtime.ensure_enabled()
        client_id = runtime.settings.platform_auth.github_oauth_client_id
        client_secret = runtime.settings.resolved_github_oauth_client_secret(runtime.env)
        if not client_id or not client_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GitHub OAuth is not configured.",
            )

        consumed = runtime.store.consume_oauth_state(state)
        if consumed is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid, expired, or replayed GitHub OAuth state.",
            )
        if not code or not code.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing GitHub OAuth authorization code.",
            )

        code_verifier, redirect_after = consumed
        callback_url = str(request.url_for("github_oauth_callback"))
        try:
            identity = await exchange_github_oauth_code(
                client_id=client_id,
                client_secret=client_secret,
                code=code.strip(),
                redirect_uri=callback_url,
                code_verifier=code_verifier,
                required_orgs=runtime.settings.platform_auth.allowed_github_orgs,
                transport=runtime.oauth_http_transport,
            )
            user = runtime.store.upsert_oauth_user(
                github_user_id=identity.github_user_id,
                login=identity.login,
                display_name=identity.display_name,
                avatar_url=identity.avatar_url,
                bootstrap_admin_logins=runtime.settings.platform_auth.bootstrap_admin_logins,
                default_role=runtime.settings.platform_auth.default_oauth_role,
            )
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except OAuthExchangeError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

        issued = runtime.store.create_session(
            user_id=user.user_id,
            ttl_hours=runtime.settings.platform_auth.session_ttl_hours,
            user_agent=request.headers.get("user-agent"),
            client_ip=_client_ip_from_request(request),
        )
        if mode == "redirect":
            redir = RedirectResponse(
                url=sanitize_relative_redirect(redirect_after),
                status_code=status.HTTP_302_FOUND,
            )
            runtime.set_session_cookie(redir, issued)
            return redir

        runtime.set_session_cookie(response, issued)
        return {
            "user": user.to_dict(),
            "session": issued.record.to_dict(),
            "csrf_token": issued.csrf_token,
            "redirect_to": sanitize_relative_redirect(redirect_after),
        }

    @router.post("/token-login")
    async def bootstrap_token_login(
        payload: TokenLoginRequest,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        runtime.ensure_enabled()
        runtime._verify_origin_if_present(request)
        expected = runtime.settings.resolved_platform_bootstrap_token(runtime.env)
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Bootstrap token login is not configured.",
            )
        if not hmac.compare_digest(payload.token.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid bootstrap operator token.",
            )
        try:
            user = runtime.store.upsert_bootstrap_operator(login=payload.login)
        except PermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        issued = runtime.store.create_session(
            user_id=user.user_id,
            ttl_hours=runtime.settings.platform_auth.session_ttl_hours,
            user_agent=request.headers.get("user-agent"),
            client_ip=_client_ip_from_request(request),
        )
        runtime.set_session_cookie(response, issued)
        return {
            "user": user.to_dict(),
            "session": issued.record.to_dict(),
            "csrf_token": issued.csrf_token,
        }

    @router.get("/me")
    async def current_principal(request: Request) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        return _principal_payload(principal)

    @router.post("/logout")
    async def logout(
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        revoked = False
        if principal.session_id is not None:
            revoked = runtime.store.revoke_session(
                user_id=principal.user.user_id,
                session_id=principal.session_id,
            )
        runtime.clear_session_cookie(response)
        return {"status": "logged_out", "revoked": revoked}

    @router.get("/sessions")
    async def list_sessions(request: Request) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        sessions = runtime.store.list_active_sessions(
            user_id=principal.user.user_id,
            current_session_id=principal.session_id,
        )
        return {"sessions": [s.to_dict() for s in sessions]}

    @router.delete("/sessions/{session_id}")
    async def revoke_single_session(
        session_id: str,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        revoked = runtime.store.revoke_session(
            user_id=principal.user.user_id,
            session_id=session_id,
        )
        if not revoked:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Active session not found.",
            )
        if principal.session_id == session_id:
            runtime.clear_session_cookie(response)
        return {"status": "revoked", "session_id": session_id}

    @router.post("/sessions/revoke-others")
    async def revoke_other_sessions(request: Request) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        if principal.session_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Revoking other sessions requires an active session credential.",
            )
        count = runtime.store.revoke_other_sessions(
            user_id=principal.user.user_id,
            keep_session_id=principal.session_id,
        )
        return {"status": "ok", "revoked_count": count}

    @router.get("/api-keys")
    async def list_api_keys(request: Request) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        keys = runtime.store.list_api_keys(user_id=principal.user.user_id)
        return {"api_keys": [k.to_dict() for k in keys]}

    @router.post("/api-keys", status_code=status.HTTP_201_CREATED)
    async def create_api_key(
        payload: CreateApiKeyRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        if principal.auth_method == "api_key":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API keys cannot mint additional API keys; use an interactive session.",
            )
        try:
            issued = runtime.store.create_api_key(
                user=principal.user,
                name=payload.name,
                scopes=payload.scopes,
                expires_in_days=payload.expires_in_days,
            )
        except RolePermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return {
            "api_key": issued.record.to_dict(),
            "raw_key": issued.raw_key,
        }

    @router.delete("/api-keys/{key_id}")
    async def revoke_api_key(
        key_id: str,
        request: Request,
    ) -> dict[str, Any]:
        principal = runtime.authenticate_request(request)
        revoked = runtime.store.revoke_api_key(
            user_id=principal.user.user_id,
            key_id=key_id,
        )
        if not revoked:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Active API key not found.",
            )
        return {"status": "revoked", "key_id": key_id}

    @router.get("/users")
    async def list_workspace_users(request: Request) -> dict[str, Any]:
        principal = require_admin(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required.",
            )
        users = runtime.store.list_users()
        return {"users": [u.to_dict() for u in users]}

    @router.patch("/users/{user_id}/role")
    async def update_workspace_user_role(
        user_id: str,
        payload: UpdateUserRoleRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_admin(request)
        if payload.role is None and payload.disabled is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide at least one of 'role' or 'disabled'.",
            )
        try:
            updated = runtime.store.update_user_role_or_status(
                actor=principal,
                target_user_id=user_id,
                new_role=payload.role,
                disabled=payload.disabled,
            )
        except RolePermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=str(exc),
            ) from exc
        except LastOwnerRemovalError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace user not found.",
            )
        return {"user": updated.to_dict()}

    return router
