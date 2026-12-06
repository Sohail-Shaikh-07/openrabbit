"""Unit and integration tests for GitHub App RS256 JWT signing and installation auth (OP-177)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from configs import GithubSettings, Settings
from github_.app_auth import (
    DEFAULT_JWT_CLOCK_SKEW_SECONDS,
    MAX_JWT_EXPIRY_SECONDS,
    GitHubAppConfigError,
    GitHubAppInstallationAuth,
    GitHubAppTokenError,
    InstallationAccessToken,
    generate_app_jwt,
    mint_installation_access_token,
)
from github_.client import GitHubAuthError, GitHubClient
from github_.manifest import GitHubAppCredentials, GitHubAppCredentialsStore


@pytest.fixture(scope="module")
def rsa_keypair() -> tuple[str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_private = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pem_public = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return pem_private, pem_public


def test_generate_app_jwt_claims_and_signature(rsa_keypair: tuple[str, str]) -> None:
    pem_private, pem_public = rsa_keypair
    fixed_now = 1_765_000_000

    token = generate_app_jwt(4242, pem_private, now=fixed_now, expiry_seconds=540)
    claims = jwt.decode(
        token,
        pem_public,
        algorithms=["RS256"],
        options={"verify_exp": False},
    )

    assert claims["iss"] == "4242"
    assert claims["iat"] == fixed_now - DEFAULT_JWT_CLOCK_SKEW_SECONDS
    assert claims["exp"] == claims["iat"] + MAX_JWT_EXPIRY_SECONDS
    assert claims["exp"] - claims["iat"] <= MAX_JWT_EXPIRY_SECONDS


def test_generate_app_jwt_supports_escaped_newlines(rsa_keypair: tuple[str, str]) -> None:
    pem_private, pem_public = rsa_keypair
    escaped = pem_private.replace("\n", "\\n")
    token = generate_app_jwt(99, escaped, now=1_765_000_000, expiry_seconds=300)
    claims = jwt.decode(
        token,
        pem_public,
        algorithms=["RS256"],
        options={"verify_exp": False},
    )
    assert claims["iss"] == "99"


def test_generate_app_jwt_validates_inputs(rsa_keypair: tuple[str, str]) -> None:
    pem_private, _ = rsa_keypair

    with pytest.raises(GitHubAppConfigError):
        generate_app_jwt(0, pem_private)
    with pytest.raises(GitHubAppConfigError):
        generate_app_jwt(-1, pem_private)
    with pytest.raises(GitHubAppConfigError):
        generate_app_jwt(123, "not-a-pem")
    with pytest.raises(ValueError):
        generate_app_jwt(123, pem_private, expiry_seconds=601)
    with pytest.raises(ValueError):
        generate_app_jwt(123, pem_private, expiry_seconds=0)


@pytest.mark.asyncio
async def test_mint_installation_access_token_success_and_scoping(
    rsa_keypair: tuple[str, str],
) -> None:
    pem_private, pem_public = rsa_keypair
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        auth_header = request.headers["Authorization"]
        assert auth_header.startswith("Bearer ")
        raw_jwt = auth_header.removeprefix("Bearer ")
        claims = jwt.decode(raw_jwt, pem_public, algorithms=["RS256"])
        assert claims["iss"] == "777"

        body = json.loads(request.content.decode("utf-8"))
        assert body == {
            "repositories": ["openrabbit"],
            "permissions": {"pull_requests": "write"},
        }
        return httpx.Response(
            201,
            json={
                "token": "ghs_secret_install_token_123",
                "expires_at": "2099-01-01T12:00:00Z",
                "permissions": {"pull_requests": "write", "checks": "write"},
                "repository_selection": "selected",
            },
        )

    result = await mint_installation_access_token(
        777,
        pem_private,
        555123,
        repositories=["openrabbit"],
        permissions={"pull_requests": "write"},
        transport=httpx.MockTransport(handler),
    )

    assert len(captured) == 1
    assert captured[0].url.path == "/app/installations/555123/access_tokens"
    assert result.installation_id == 555123
    assert result.token == "ghs_secret_install_token_123"
    assert result.permissions == {"pull_requests": "write", "checks": "write"}
    assert result.repository_selection == "selected"
    assert result.expires_at == datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
    assert "ghs_secret_install_token_123" not in repr(result)


@pytest.mark.asyncio
async def test_mint_installation_access_token_errors(rsa_keypair: tuple[str, str]) -> None:
    pem_private, _ = rsa_keypair

    with pytest.raises(GitHubAppTokenError):
        await mint_installation_access_token(
            777,
            pem_private,
            9001,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(404, json={"message": "Not Found"})
            ),
        )

    with pytest.raises(GitHubAppTokenError):
        await mint_installation_access_token(
            777,
            pem_private,
            9001,
            transport=httpx.MockTransport(lambda _req: httpx.Response(201, text="not-json")),
        )


@pytest.mark.asyncio
async def test_installation_auth_caches_refreshes_and_deduplicates_concurrency(
    rsa_keypair: tuple[str, str],
) -> None:
    pem_private, _ = rsa_keypair
    clock = [datetime(2026, 12, 6, 12, 0, tzinfo=UTC)]
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        expires = clock[0] + timedelta(minutes=10)
        return httpx.Response(
            201,
            json={
                "token": f"ghs_tok_{calls}",
                "expires_at": expires.isoformat(),
                "permissions": {"pull_requests": "write"},
                "repository_selection": "all",
            },
        )

    auth = GitHubAppInstallationAuth(
        101,
        pem_private,
        min_ttl_seconds=60.0,
        transport=httpx.MockTransport(handler),
        now_fn=lambda: clock[0],
    )
    assert pem_private not in repr(auth)

    # 10 concurrent calls for the same installation must mint only 1 token.
    tokens = await asyncio.gather(*(auth.get_token_string(88) for _ in range(10)))
    assert tokens == ["ghs_tok_1"] * 10
    assert calls == 1

    # Advance 8m30s (90s TTL left > 60s margin) -> cache hit.
    clock[0] += timedelta(minutes=8, seconds=30)
    assert await auth.get_token_string(88) == "ghs_tok_1"
    assert calls == 1

    # Advance another 40s (50s TTL left < 60s margin) -> proactive refresh.
    clock[0] += timedelta(seconds=40)
    assert await auth.get_token_string(88) == "ghs_tok_2"
    assert calls == 2

    # Manual invalidation forces a new mint.
    auth.invalidate(88)
    assert await auth.get_token_string(88) == "ghs_tok_3"
    assert calls == 3


def test_installation_auth_from_settings_and_manifest_store(
    tmp_path: Path,
    rsa_keypair: tuple[str, str],
) -> None:
    pem_private, _ = rsa_keypair
    store_path = tmp_path / ".openrabbit" / "github_app.json"
    store = GitHubAppCredentialsStore(store_path)
    store.save(
        GitHubAppCredentials(
            app_id=313,
            slug="openrabbit-app",
            name="OpenRabbit App",
            html_url="https://github.com/apps/openrabbit-app",
            owner_login="Sohail-Shaikh-07",
            client_id="Iv1.313",
            client_secret="client-sec",
            webhook_secret="wh-sec",
            pem=pem_private,
        )
    )

    settings = Settings()
    from_disk = GitHubAppInstallationAuth.from_settings(
        settings,
        env={},
        credentials_store=store,
    )
    assert from_disk.app_id == 313

    # Explicit settings + env override manifest store.
    pem_file = tmp_path / "override.pem"
    pem_file.write_text(pem_private, encoding="utf-8")
    override_settings = Settings(github=GithubSettings(app_id=909, private_key_path=str(pem_file)))
    from_cfg = GitHubAppInstallationAuth.from_settings(
        override_settings,
        env={},
        credentials_store=store,
    )
    assert from_cfg.app_id == 909

    with pytest.raises(GitHubAppConfigError):
        GitHubAppInstallationAuth.from_settings(
            Settings(),
            env={},
            credentials_store=GitHubAppCredentialsStore(tmp_path / "missing.json"),
        )


@pytest.mark.asyncio
async def test_github_client_app_installation_and_pat_fallback(
    tmp_path: Path,
    rsa_keypair: tuple[str, str],
) -> None:
    pem_private, _ = rsa_keypair
    mint_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mint_calls
        if request.url.path == "/app/installations/77/access_tokens":
            mint_calls += 1
            return httpx.Response(
                201,
                json={
                    "token": f"ghs_client_{mint_calls}",
                    "expires_at": "2099-01-01T00:00:00Z",
                    "permissions": {"pull_requests": "write"},
                },
            )
        if request.url.path == "/repos/owner/repo":
            # Force a single 401 on the first minted token to verify automatic refresh.
            if request.headers["Authorization"] == "Bearer ghs_client_1":
                return httpx.Response(401, json={"message": "Bad credentials"})
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "name": "repo",
                    "full_name": "owner/repo",
                    "private": False,
                    "default_branch": "main",
                    "html_url": "https://github.com/owner/repo",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    auth = GitHubAppInstallationAuth(55, pem_private, transport=transport)

    async with await GitHubClient.from_app_installation(77, auth, transport=transport) as client:
        repo = await client.get_repository("owner", "repo")
        assert repo.full_name == "owner/repo"
        assert mint_calls == 2

    # resolve_from_settings preserves PAT mode cleanly when no installation_id is set.
    pat_client = await GitHubClient.resolve_from_settings(
        Settings(github=GithubSettings(token="ghp_legacy_pat")),
        env={},
        credentials_store=GitHubAppCredentialsStore(tmp_path / "none.json"),
    )
    async with pat_client:
        assert pat_client._client.headers["Authorization"] == "Bearer ghp_legacy_pat"

    # resolve_from_settings uses App installation auth when installation_id is present.
    store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    store.save(
        GitHubAppCredentials(
            app_id=55,
            slug="openrabbit-ci",
            name="OpenRabbit CI",
            html_url="https://github.com/apps/openrabbit-ci",
            owner_login="Sohail-Shaikh-07",
            client_id="Iv1.55",
            client_secret="sec",
            webhook_secret="wh",
            pem=pem_private,
        )
    )
    app_client = await GitHubClient.resolve_from_settings(
        Settings(github=GithubSettings(installation_id=77)),
        env={},
        credentials_store=store,
        transport=transport,
    )
    async with app_client:
        assert app_client._client.headers["Authorization"].startswith("Bearer ghs_client_")

    # Passing explicit installation_id without App creds raises GitHubAuthError.
    with pytest.raises(GitHubAuthError):
        await GitHubClient.resolve_from_settings(
            Settings(),
            installation_id=77,
            env={},
            credentials_store=GitHubAppCredentialsStore(tmp_path / "missing.json"),
        )


def test_installation_access_token_is_valid_boundary() -> None:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    token = InstallationAccessToken(
        installation_id=1,
        token="ghs_x",
        expires_at=now + timedelta(seconds=60),
        permissions={},
    )
    assert token.is_valid(min_ttl_seconds=60.0, now=now) is True
    assert token.is_valid(min_ttl_seconds=61.0, now=now) is False
