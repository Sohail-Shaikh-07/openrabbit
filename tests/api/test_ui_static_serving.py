"""Tests for single-port FastAPI static Web Platform SPA serving (OP-219)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import HEALTH_PATH, OPENRABBIT_UI_DIST_ENV, create_app, resolve_ui_dist_dir
from configs import Settings


def _make_fake_dist(root: Path) -> Path:
    dist = root / "web" / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><body><div id='root'>OpenRabbit SPA</div></body></html>",
        encoding="utf-8",
    )
    (assets / "index-bundle.js").write_text(
        "console.log('openrabbit');",
        encoding="utf-8",
    )
    (dist / ".env.secret").write_text("DO_NOT_SERVE=1", encoding="utf-8")
    return dist


def test_single_port_spa_serves_index_assets_client_routes_and_preserves_api_404s(
    tmp_path: Path,
) -> None:
    dist = _make_fake_dist(tmp_path)
    app = create_app(Settings(), serve_ui=True, ui_dist_dir=dist)
    client = TestClient(app)

    # Root and SPA client routes serve index.html with no-cache
    root_res = client.get("/")
    assert root_res.status_code == 200
    assert "OpenRabbit SPA" in root_res.text
    assert root_res.headers["cache-control"] == "no-cache"

    spa_res = client.get("/settings/repositories")
    assert spa_res.status_code == 200
    assert "OpenRabbit SPA" in spa_res.text

    # Fingerprinted assets serve immutable cache headers
    js_res = client.get("/assets/index-bundle.js")
    assert js_res.status_code == 200
    assert "console.log('openrabbit')" in js_res.text
    assert "immutable" in js_res.headers["cache-control"]

    # Missing asset files (.js, .css, .map) return 404 instead of text/html
    assert client.get("/assets/does-not-exist.js").status_code == 404
    assert client.get("/favicon.ico").status_code == 404

    # Dotfiles and path-traversal attempts fail closed with 404
    (tmp_path / "outside.txt").write_text("secret outside dist", encoding="utf-8")
    assert client.get("/.env.secret").status_code == 404
    assert client.get("/..%2F..%2Fetc%2Fpasswd").status_code == 404
    assert client.get("/assets/..%2F..%2Foutside.txt").status_code == 404
    assert client.get("/outside.txt").status_code == 404

    # Reserved backend prefixes (/api/*, /webhooks/*, /health, /github-app/*) never serve SPA HTML
    assert client.get(HEALTH_PATH).status_code == 200
    assert client.get(HEALTH_PATH).json()["status"] == "ok"
    unknown_api = client.get("/api/v1/nonexistent-endpoint")
    assert unknown_api.status_code == 404
    assert "OpenRabbit SPA" not in unknown_api.text
    assert client.get("/webhooks/unknown").status_code == 404


def test_resolve_ui_dist_dir_honors_explicit_and_env_overrides(tmp_path: Path) -> None:
    dist = _make_fake_dist(tmp_path)
    empty_ws = tmp_path / "empty-ws"
    empty_ws.mkdir()

    assert resolve_ui_dist_dir(empty_ws, explicit_dir=dist) == dist.resolve()
    assert (
        resolve_ui_dist_dir(
            empty_ws,
            env={OPENRABBIT_UI_DIST_ENV: str(dist)},
        )
        == dist.resolve()
    )
    assert (
        resolve_ui_dist_dir(
            empty_ws,
            explicit_dir=empty_ws / "missing",
        )
        is None
    )

    with pytest.raises(FileNotFoundError):
        create_app(Settings(), serve_ui=True, ui_dist_dir=empty_ws / "missing")
