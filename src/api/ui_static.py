"""Single-port FastAPI static Web Platform SPA serving (OP-219).

Mounts a compiled Vite ``web/dist`` bundle onto the OpenRabbit FastAPI server
with strict security boundaries:

* Resolves candidate paths via :meth:`pathlib.Path.resolve` and verifies
  :meth:`pathlib.Path.is_relative_to` against the canonical bundle root so
  ``..`` segments, encoded traversal sequences, and symlinks pointing outside
  ``dist/`` always fail closed with ``404``.
* Never intercepts backend namespaces (``/api``, ``/webhooks``, ``/health``,
  ``/github-app``), preserving native JSON ``404`` responses for unknown API
  endpoints.
* Returns ``404`` for missing asset requests carrying a file extension (such as
  ``/assets/missing.js``) so browsers never receive ``text/html`` for missing
  scripts or stylesheets.
* Serves ``index.html`` with ``Cache-Control: no-cache`` for root and client
  SPA routes, and ``Cache-Control: public, max-age=31536000, immutable`` for
  fingerprinted ``/assets/*`` bundles.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse

OPENRABBIT_UI_DIST_ENV = "OPENRABBIT_UI_DIST"
DEFAULT_DOCKER_UI_DIST = Path("/opt/openrabbit/web-dist")
RESERVED_BACKEND_PREFIXES: frozenset[str] = frozenset(
    {
        "api",
        "mcp",
        "webhooks",
        "health",
        "github-app",
    }
)


def resolve_ui_dist_dir(
    workspace_root: Path,
    explicit_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate a compiled Web Platform ``dist`` directory containing ``index.html``."""
    effective_env = env if env is not None else os.environ

    if explicit_dir is not None:
        candidate = Path(explicit_dir).expanduser().resolve()
        return candidate if (candidate / "index.html").is_file() else None

    env_raw = (effective_env.get(OPENRABBIT_UI_DIST_ENV) or "").strip()
    if env_raw:
        env_candidate = Path(env_raw).expanduser().resolve()
        return env_candidate if (env_candidate / "index.html").is_file() else None

    for default_candidate in (
        workspace_root.resolve() / "web" / "dist",
        Path(__file__).resolve().parents[2] / "web" / "dist",
        DEFAULT_DOCKER_UI_DIST,
    ):
        try:
            resolved = default_candidate.resolve()
        except OSError:
            continue
        if (resolved / "index.html").is_file():
            return resolved
    return None


def _is_reserved_backend_path(rel_posix: str) -> bool:
    if not rel_posix:
        return False
    first_segment = rel_posix.split("/", 1)[0].strip().lower()
    return first_segment in RESERVED_BACKEND_PREFIXES


def mount_spa_static_ui(app: FastAPI, ui_dist_dir: Path | str) -> Path:
    """Register root and catch-all SPA static file handlers on ``app``."""
    resolved_root = Path(ui_dist_dir).expanduser().resolve()
    index_file = (resolved_root / "index.html").resolve()
    if not index_file.is_relative_to(resolved_root) or not index_file.is_file():
        raise FileNotFoundError(f"Compiled Web Platform index.html not found under {resolved_root}")

    @app.get("/", include_in_schema=False)
    async def serve_spa_index() -> FileResponse:
        return FileResponse(
            index_file,
            media_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/{spa_path:path}", include_in_schema=False)
    async def serve_spa_or_static_asset(spa_path: str) -> FileResponse:
        if "\x00" in spa_path or "\\" in spa_path:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        cleaned = spa_path.strip("/")
        if not cleaned:
            return FileResponse(
                index_file,
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )

        if _is_reserved_backend_path(cleaned):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        parts = PurePosixPath(cleaned).parts
        if any(part in {"..", "."} or part.startswith(".") for part in parts):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        try:
            candidate = (resolved_root / Path(*parts)).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found") from exc

        if not candidate.is_relative_to(resolved_root):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        if candidate.is_file():
            cache_header = (
                "public, max-age=31536000, immutable" if parts[0] == "assets" else "no-cache"
            )
            return FileResponse(candidate, headers={"Cache-Control": cache_header})

        # Missing explicit asset files (.js, .css, .png, .ico, .map, etc.) return 404
        if PurePosixPath(parts[-1]).suffix:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

        return FileResponse(
            index_file,
            media_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    return resolved_root
