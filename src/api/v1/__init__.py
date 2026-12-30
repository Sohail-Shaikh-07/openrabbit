"""Versioned `/api/v1` HTTP routes for the OpenRabbit Web Platform (v2.4)."""

from __future__ import annotations

from api.v1.auth_routes import PlatformAuthRuntime, build_auth_router

__all__ = [
    "PlatformAuthRuntime",
    "build_auth_router",
]
