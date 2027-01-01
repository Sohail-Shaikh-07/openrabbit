"""Root ``Settings`` class and YAML loader.

Two entry points:

- :func:`load_settings` reads layered OpenRabbit config and merges
  environment variables.
- :class:`Settings` is the Pydantic root model; instantiate it directly with
  a dict (mostly for testing).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, PrivateAttr

from configs.schema import (
    ApprovabilitySettings,
    DigestSettings,
    GithubSettings,
    KnowledgeSettings,
    MemorySettings,
    ModelSettings,
    PlatformAuthSettings,
    PollingSettings,
    QualityGateSettings,
    QualitySettings,
    RepositorySettings,
    ReviewSettings,
    StorageSettings,
    WebhookSettings,
    WorkspaceDefaultsSettings,
)

CONFIG_SUBDIR = ".openrabbit"
LEGACY_CONFIG_SUBDIR = ".codereviewer"
CONFIG_FILENAME = "config.yml"
USER_CONFIG_DIR = ".openrabbit"
ENV_PREFIX = "OPENRABBIT_"
ENV_DELIMITER = "__"
_MODEL_SECRET_KEY_MARKERS = ("api_key", "secret", "token", "password", "credential")
_MODEL_SECRET_SAFE_KEYS = {"api_key_env"}
_CONNECTOR_SECRET_KEY_MARKERS = ("api_key", "secret", "token", "password", "credential")
_CONNECTOR_SECRET_SAFE_KEYS = {"api_key_env", "token_env", "auth_token_env"}
_WEBHOOK_SECRET_KEY_MARKERS = ("secret", "token", "password", "credential")
_WEBHOOK_SECRET_SAFE_KEYS = {"secret_env"}
_DIGEST_SECRET_KEY_MARKERS = (
    "webhook_url",
    "slack_url",
    "discord_url",
    "secret",
    "token",
    "password",
    "credential",
)
_DIGEST_SECRET_SAFE_KEYS = {"slack_webhook_url_env", "discord_webhook_url_env"}
_PLATFORM_AUTH_SECRET_KEY_MARKERS = (
    "client_secret",
    "oauth_secret",
    "session_secret",
    "bootstrap_token",
    "secret",
    "token",
    "password",
    "credential",
    "api_key",
)
_PLATFORM_AUTH_SECRET_SAFE_KEYS = {
    "github_oauth_client_secret_env",
    "bootstrap_token_env",
}


class ConfigNotFoundError(FileNotFoundError):
    """Raised when no OpenRabbit config file can be located."""


class Settings(BaseModel):
    """Root OpenRabbit configuration."""

    model_config = ConfigDict(extra="forbid")

    review: ReviewSettings = ReviewSettings()
    model: ModelSettings = ModelSettings()
    polling: PollingSettings = PollingSettings()
    github: GithubSettings = GithubSettings()
    webhook: WebhookSettings = WebhookSettings()
    repository: RepositorySettings = RepositorySettings()
    memory: MemorySettings = MemorySettings()
    quality: QualitySettings = QualitySettings()
    quality_gates: QualityGateSettings = QualityGateSettings()
    knowledge: KnowledgeSettings = KnowledgeSettings()
    storage: StorageSettings = StorageSettings()
    approvability: ApprovabilitySettings = ApprovabilitySettings()
    digests: DigestSettings = DigestSettings()
    platform_auth: PlatformAuthSettings = PlatformAuthSettings()
    workspace: WorkspaceDefaultsSettings = WorkspaceDefaultsSettings()
    _config_dir: Path | None = PrivateAttr(default=None)
    _workspace_root: Path | None = PrivateAttr(default=None)

    def resolved_github_token(self, env: dict[str, str] | None = None) -> str | None:
        """Return the GitHub token using the documented precedence rules.

        Order:

        1. ``OPENRABBIT_GITHUB__TOKEN`` env override (already merged into
           ``self.github.token`` by :func:`load_settings`).
        2. The env variable named by ``github.token_env`` (default ``GITHUB_TOKEN``).
        """
        if self.github.token:
            return self.github.token
        source = env if env is not None else os.environ
        token = source.get(self.github.token_env)
        if token:
            return token
        return _persistent_windows_env(self.github.token_env)

    def resolved_github_app_private_key(
        self,
        env: dict[str, str] | None = None,
    ) -> str | None:
        """Return the GitHub App PEM private key from env or ``private_key_path``."""
        source = env if env is not None else os.environ
        pem = source.get(self.github.private_key_env)
        if pem and pem.strip():
            return pem.strip()
        if env is None:
            persisted = _persistent_windows_env(self.github.private_key_env)
            if persisted:
                return persisted
        if self.github.private_key_path:
            raw = Path(self.github.private_key_path).expanduser()
            candidate = raw if raw.is_absolute() else (self.resolved_workspace_root() / raw)
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8").strip()
                if text:
                    return text
        return None

    def resolved_model_api_key(self, env: dict[str, str] | None = None) -> str | None:
        """Return the model provider API key from the configured environment name."""
        source = env if env is not None else os.environ
        token = source.get(self.model.api_key_env)
        if token:
            return token
        return _persistent_windows_env(self.model.api_key_env)

    def resolved_webhook_secret(self, env: dict[str, str] | None = None) -> str | None:
        """Return the webhook secret from its configured environment variable."""
        source = env if env is not None else os.environ
        secret = source.get(self.webhook.secret_env)
        if secret:
            return secret
        return _persistent_windows_env(self.webhook.secret_env)

    def resolved_memory_path(self) -> Path:
        """Return the SQLite path used for local PR memory."""
        if self.memory.path:
            raw = Path(self.memory.path).expanduser()
            if raw.is_absolute():
                return raw
            base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
            return (base / raw).resolve()
        base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
        return base / "state" / "openrabbit.db"

    def resolved_workspace_root(self) -> Path:
        """Return the local repository root used for quality-gate commands."""
        return (self._workspace_root or Path.cwd()).resolve()

    def resolved_storage_path(self) -> Path:
        """Return the SQLite path used for persistent jobs and run records."""
        if self.storage.sqlite_path:
            raw = Path(self.storage.sqlite_path).expanduser()
            if raw.is_absolute():
                return raw
            base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
            return (base / raw).resolve()
        base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
        return base / "state" / "openrabbit_platform.db"

    def resolved_postgres_dsn(self, env: dict[str, str] | None = None) -> str | None:
        """Return the PostgreSQL DSN from its configured environment variable."""
        source = env if env is not None else os.environ
        dsn = source.get(self.storage.postgres_dsn_env)
        if dsn:
            return dsn
        return _persistent_windows_env(self.storage.postgres_dsn_env)

    def resolved_slack_webhook_url(self, env: dict[str, str] | None = None) -> str | None:
        """Return the Slack incoming webhook URL from its configured environment variable."""
        source = env if env is not None else os.environ
        raw = source.get(self.digests.slack_webhook_url_env)
        if raw and raw.strip():
            return raw.strip()
        if env is None:
            return _persistent_windows_env(self.digests.slack_webhook_url_env)
        return None

    def resolved_discord_webhook_url(self, env: dict[str, str] | None = None) -> str | None:
        """Return the Discord webhook URL from its configured environment variable."""
        source = env if env is not None else os.environ
        raw = source.get(self.digests.discord_webhook_url_env)
        if raw and raw.strip():
            return raw.strip()
        if env is None:
            return _persistent_windows_env(self.digests.discord_webhook_url_env)
        return None

    def resolved_digest_ledger_path(self) -> Path:
        """Return the SQLite path used for idempotent digest period deliveries."""
        base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
        return base / "state" / "digest_deliveries.db"

    def resolved_github_oauth_client_secret(self, env: dict[str, str] | None = None) -> str | None:
        """Return the GitHub OAuth client secret from its configured environment variable."""
        source = env if env is not None else os.environ
        raw = source.get(self.platform_auth.github_oauth_client_secret_env)
        if raw and raw.strip():
            return raw.strip()
        if env is None:
            return _persistent_windows_env(self.platform_auth.github_oauth_client_secret_env)
        return None

    def resolved_platform_bootstrap_token(self, env: dict[str, str] | None = None) -> str | None:
        """Return the local self-hosted bootstrap operator token from its env var."""
        source = env if env is not None else os.environ
        raw = source.get(self.platform_auth.bootstrap_token_env)
        if raw and raw.strip():
            return raw.strip()
        if env is None:
            return _persistent_windows_env(self.platform_auth.bootstrap_token_env)
        return None

    def resolved_platform_auth_db_path(self) -> Path:
        """Return the SQLite database path used for platform users, sessions, and API keys."""
        if self.platform_auth.sqlite_path:
            raw = Path(self.platform_auth.sqlite_path).expanduser()
            if raw.is_absolute():
                return raw
            base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
            return (base / raw).resolve()
        base = self._config_dir or Path.cwd() / CONFIG_SUBDIR
        return base / "state" / "platform_auth.db"


def find_config_file(start: Path) -> Path:
    """Locate the config file by walking up from ``start``.

    Raises:
        ConfigNotFoundError: If no ``.openrabbit/config.yml`` or legacy
            ``.codereviewer/config.yml`` is found in
            ``start`` or any of its parents.
    """
    start = start.resolve()
    for directory in (start, *start.parents):
        candidates = (
            directory / CONFIG_SUBDIR / CONFIG_FILENAME,
            directory / LEGACY_CONFIG_SUBDIR / CONFIG_FILENAME,
        )
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    raise ConfigNotFoundError(
        f"No {CONFIG_SUBDIR}/{CONFIG_FILENAME} or "
        f"{LEGACY_CONFIG_SUBDIR}/{CONFIG_FILENAME} found in {start} or any parent. "
        f"Run `openrabbit init` first, or create ~/{USER_CONFIG_DIR}/{CONFIG_FILENAME} "
        "for user-level defaults."
    )


def find_user_config_file(home: Path | None = None) -> Path | None:
    """Return the optional user-level config file."""
    root = (home or Path.home()).resolve()
    candidate = root / USER_CONFIG_DIR / CONFIG_FILENAME
    return candidate if candidate.is_file() else None


def load_settings(
    start: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> Settings:
    """Load and validate layered settings from disk and the environment.

    Precedence, from weakest to strongest:

    1. Schema defaults.
    2. Optional user config at ``~/.openrabbit/config.yml``.
    3. Repository config at ``.openrabbit/config.yml`` or legacy
       ``.codereviewer/config.yml`` found by walking up from ``start``.
    4. ``OPENRABBIT_...`` environment overrides.

    Args:
        start: Directory to begin the upward search from. Defaults to the
            current working directory.
        env: Environment mapping. Defaults to :data:`os.environ`. Passed in
            during tests to avoid global state.
        home: Home directory used to locate the optional user config. Defaults
            to :func:`Path.home`. Passed in during tests to avoid global state.

    Returns:
        A validated :class:`Settings` instance.
    """
    env_map = env if env is not None else dict(os.environ)
    start = start or Path.cwd()

    user_config_path = find_user_config_file(home)
    user_raw = _read_optional_config(user_config_path)

    repo_config_path = _find_repo_config_file(start, user_config_path=user_config_path)
    if repo_config_path is None and user_config_path is None:
        raise ConfigNotFoundError(
            f"No {CONFIG_SUBDIR}/{CONFIG_FILENAME}, "
            f"{LEGACY_CONFIG_SUBDIR}/{CONFIG_FILENAME}, or "
            f"~/{USER_CONFIG_DIR}/{CONFIG_FILENAME} found. "
            "Run `openrabbit init` first."
        )
    repo_raw = _read_optional_config(repo_config_path)

    raw = _deep_merge(user_raw, repo_raw)
    overrides = _env_overrides(env_map)
    _reject_inline_model_secrets(overrides)
    _reject_inline_connector_secrets(overrides)
    _reject_inline_webhook_secrets(overrides)
    _reject_inline_digest_secrets(overrides)
    _reject_inline_platform_auth_secrets(overrides)
    merged = _deep_merge(raw, overrides)
    settings = Settings.model_validate(merged)
    if repo_config_path is not None:
        settings._config_dir = repo_config_path.parent
        settings._workspace_root = repo_config_path.parent.parent.resolve()
    elif user_config_path is not None:
        settings._config_dir = user_config_path.parent
        settings._workspace_root = start.resolve()
    return settings


def _find_repo_config_file(start: Path, *, user_config_path: Path | None) -> Path | None:
    try:
        config_path = find_config_file(start)
    except ConfigNotFoundError:
        return None

    if user_config_path is not None and _same_path(config_path, user_config_path):
        return None
    return config_path


def _read_optional_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    raw = _read_yaml(path)
    _reject_inline_model_secrets(raw)
    _reject_inline_connector_secrets(raw)
    _reject_inline_webhook_secrets(raw)
    _reject_inline_digest_secrets(raw)
    _reject_inline_platform_auth_secrets(raw)
    return raw


def _read_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level")
    return {key: ({} if value is None else value) for key, value in loaded.items()}


def _env_overrides(env: dict[str, str]) -> dict[str, Any]:
    """Translate ``OPENRABBIT_SECTION__FIELD=value`` env vars into nested dicts."""
    out: dict[str, Any] = {}
    for key, value in env.items():
        if not key.startswith(ENV_PREFIX):
            continue
        path = key[len(ENV_PREFIX) :].lower().split(ENV_DELIMITER)
        if not all(part for part in path):
            continue
        cursor = out
        for segment in path[:-1]:
            cursor = cursor.setdefault(segment, {})
            if not isinstance(cursor, dict):
                # A leaf value was set earlier by a more specific override.
                # Skip this conflicting entry rather than corrupting the tree.
                cursor = {}
                break
        cursor[path[-1]] = _coerce_scalar(value)
    return out


def _coerce_scalar(value: str) -> bool | int | float | str:
    lowered = value.strip().lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def deep_merge_config(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overrides`` onto ``base`` without mutating either mapping."""
    return _deep_merge(base, overrides)


def validate_no_inline_secrets(config: dict[str, Any]) -> None:
    """Reject inline model, connector, webhook, digest, or platform_auth secrets."""
    _reject_inline_model_secrets(config)
    _reject_inline_connector_secrets(config)
    _reject_inline_webhook_secrets(config)
    _reject_inline_digest_secrets(config)
    _reject_inline_platform_auth_secrets(config)


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _same_path(left: Path, right: Path) -> bool:
    return left.resolve() == right.resolve()


def _reject_inline_model_secrets(config: dict[str, Any]) -> None:
    model_config = config.get("model")
    if not isinstance(model_config, dict):
        return

    for key in model_config:
        normalized = str(key).strip().lower()
        if normalized in _MODEL_SECRET_SAFE_KEYS:
            continue
        if any(marker in normalized for marker in _MODEL_SECRET_KEY_MARKERS):
            raise ValueError(
                f"model.{key} is not supported. Store provider secrets in an "
                "environment variable and set model.api_key_env to that variable name."
            )


def _reject_inline_connector_secrets(config: dict[str, Any]) -> None:
    knowledge_config = config.get("knowledge")
    if isinstance(knowledge_config, dict):
        _reject_inline_secret_keys(knowledge_config, path=("knowledge",))


def _reject_inline_webhook_secrets(config: dict[str, Any]) -> None:
    webhook_config = config.get("webhook")
    if not isinstance(webhook_config, dict):
        return
    for key in webhook_config:
        key_text = str(key).strip()
        normalized = key_text.lower()
        if normalized in _WEBHOOK_SECRET_SAFE_KEYS:
            continue
        if any(marker in normalized for marker in _WEBHOOK_SECRET_KEY_MARKERS):
            raise ValueError(
                f"webhook.{key_text} is not supported. Store the webhook secret in an "
                "environment variable and set webhook.secret_env to that variable name."
            )


def _reject_inline_digest_secrets(config: dict[str, Any]) -> None:
    digests_config = config.get("digests")
    if not isinstance(digests_config, dict):
        return
    for key in digests_config:
        key_text = str(key).strip()
        normalized = key_text.lower()
        if normalized in _DIGEST_SECRET_SAFE_KEYS:
            continue
        if any(marker in normalized for marker in _DIGEST_SECRET_KEY_MARKERS):
            raise ValueError(
                f"digests.{key_text} is not supported. Store Slack/Discord webhook URLs in "
                "environment variables and set slack_webhook_url_env or discord_webhook_url_env."
            )


def _reject_inline_platform_auth_secrets(config: dict[str, Any]) -> None:
    auth_config = config.get("platform_auth")
    if not isinstance(auth_config, dict):
        return
    for key in auth_config:
        key_text = str(key).strip()
        normalized = key_text.lower()
        if normalized in _PLATFORM_AUTH_SECRET_SAFE_KEYS:
            continue
        if any(marker in normalized for marker in _PLATFORM_AUTH_SECRET_KEY_MARKERS):
            raise ValueError(
                f"platform_auth.{key_text} is not supported. Store OAuth client secrets and "
                "bootstrap tokens in environment variables and set github_oauth_client_secret_env "
                "or bootstrap_token_env."
            )


def _reject_inline_secret_keys(config: dict[str, Any], *, path: tuple[str, ...]) -> None:
    for key, value in config.items():
        key_text = str(key).strip()
        normalized = key_text.lower()
        current_path = (*path, key_text)
        if normalized not in _CONNECTOR_SECRET_SAFE_KEYS and any(
            marker in normalized for marker in _CONNECTOR_SECRET_KEY_MARKERS
        ):
            dotted = ".".join(current_path)
            raise ValueError(
                f"{dotted} is not supported. Store connector secrets in an "
                "environment variable and set token_env or api_key_env to that variable name."
            )
        if isinstance(value, dict):
            _reject_inline_secret_keys(value, path=current_path)


def _persistent_windows_env(name: str) -> str | None:
    """Read a persistent Windows User/Machine env var when process env is stale."""
    if sys.platform != "win32":
        return None

    try:
        import winreg
    except ImportError:  # pragma: no cover - defensive for unusual runtimes
        return None

    for root, path in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    ):
        try:
            with winreg.OpenKey(root, path) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        text = str(value).strip()
        if text:
            return text

    return None
