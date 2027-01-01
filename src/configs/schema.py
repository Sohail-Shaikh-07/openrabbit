"""Pydantic models for OpenRabbit configuration.

The on-disk format is ``<repo>/.openrabbit/config.yml``. Environment
variables prefixed with ``OPENRABBIT_`` override individual fields using a
``__`` delimiter (e.g. ``OPENRABBIT_POLLING__INTERVAL_SECONDS=30``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AstLanguage = Literal[
    "python",
    "javascript",
    "typescript",
    "tsx",
    "go",
    "rust",
    "java",
    "c",
    "cpp",
    "csharp",
    "c_sharp",
    "ruby",
    "php",
]
AstSymbolKind = Literal["function", "method", "class"]
DetectionMode = Literal["budget", "balanced", "precise", "ultra"]
CorrectnessInvocation = Literal["automatic", "manual", "off"]
CheckRunAgentsInvocation = Literal["automatic_with_files", "always", "manual", "off"]
MinCommentSeverity = Literal["low", "medium", "high", "critical", "off"]

DEPENDABOT_LOGINS: frozenset[str] = frozenset(
    {
        "dependabot[bot]",
        "dependabot-preview[bot]",
        "dependabot",
    }
)
PersonalToggleChoice = Literal["repo_default", "on", "off"]
PersonalCorrectnessChoice = Literal["repo_default", "automatic", "manual", "off"]
PersonalCheckRunAgentsChoice = Literal[
    "repo_default",
    "automatic_with_files",
    "always",
    "manual",
    "off",
]
PersonalDetectionModeChoice = Literal["repo_default", "budget", "balanced", "precise", "ultra"]
PersonalMinSeverityChoice = Literal[
    "repo_default",
    "low",
    "medium",
    "high",
    "critical",
    "off",
]


class AstInstruction(BaseModel):
    """Review guidance scoped to changed AST symbols."""

    model_config = ConfigDict(extra="forbid")

    path: str
    languages: list[AstLanguage] = Field(default_factory=list)
    symbols: list[AstSymbolKind] = Field(min_length=1)
    name_pattern: str = "*"
    instructions: str

    @field_validator("path", "name_pattern", "instructions")
    @classmethod
    def _normalise_required_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("AST instruction text fields must be non-empty")
        return stripped

    @field_validator("languages")
    @classmethod
    def _normalise_languages(cls, values: list[str]) -> list[str]:
        normalized = ["csharp" if item == "c_sharp" else item for item in values]
        return list(dict.fromkeys(normalized))

    @field_validator("symbols")
    @classmethod
    def _deduplicate_values(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))


class PathInstruction(BaseModel):
    """Path-specific review guidance."""

    model_config = ConfigDict(extra="forbid")

    path: str
    exclude: list[str] = Field(default_factory=list)
    instructions: str

    @field_validator("path", "instructions")
    @classmethod
    def _non_empty_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("path instructions must be non-empty")
        return stripped

    @field_validator("exclude")
    @classmethod
    def _normalise_exclude_patterns(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(value.strip() for value in values if value.strip()))


class ReviewSettings(BaseModel):
    """Which review agents are enabled for this repository."""

    model_config = ConfigDict(extra="forbid")

    security: bool = True
    performance: bool = True
    architecture: bool = True
    bug: bool = True
    test_coverage: bool = True
    style: bool = False
    profile: Literal["chill", "assertive"] = "assertive"
    detection_mode: DetectionMode = "balanced"
    correctness_invocation: CorrectnessInvocation = "automatic"
    check_run_agents_invocation: CheckRunAgentsInvocation = "automatic_with_files"
    status_summaries_enabled: bool = True
    min_comment_severity: MinCommentSeverity = "off"
    max_automatic_reviews_per_pr: int | None = Field(default=None, ge=1, le=100)
    max_file_size_kb: int | None = Field(default=None, ge=1, le=102400)
    review_draft_prs: bool = False
    auto_merge_fix_prs: bool = False
    auto_assign_reviewer: bool = False
    skip_dependabot: bool = True
    review_cross_repo_prs: bool = False
    skip_authors: list[str] = Field(default_factory=list)
    skip_labels: list[str] = Field(default_factory=list)
    skip_target_branches: list[str] = Field(default_factory=list)
    always_review_labels: list[str] = Field(default_factory=list)
    release_ref_patterns: list[str] = Field(default_factory=list)
    max_tokens_per_pr: int | None = Field(default=None, ge=1000, le=2_000_000)
    max_cost_per_pr_usd: float | None = Field(default=None, gt=0.0, le=100.0)
    path_include: list[str] = Field(default_factory=list)
    path_exclude: list[str] = Field(default_factory=list)
    ignore_patterns: list[str] = Field(default_factory=list)
    path_instructions: list[PathInstruction] = Field(default_factory=list)
    ast_instructions: list[AstInstruction] = Field(default_factory=list)
    max_files: int = Field(default=80, ge=1, le=500)
    max_changed_lines: int = Field(default=4000, ge=1, le=50000)
    include_generated: bool = False
    auto_summarize_prs: bool = True
    post_summary_in_pr_description: bool = True

    @field_validator("path_include", "path_exclude")
    @classmethod
    def _normalise_path_patterns(cls, values: list[str]) -> list[str]:
        return [value.strip() for value in values if value.strip()]

    @field_validator("ignore_patterns")
    @classmethod
    def _normalise_ignore_patterns(cls, values: list[str]) -> list[str]:
        return [value.rstrip("\r\n") for value in values if value.strip()]

    @field_validator(
        "skip_authors",
        "skip_labels",
        "skip_target_branches",
        "always_review_labels",
        "release_ref_patterns",
    )
    @classmethod
    def _normalise_filter_lists(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in values:
            item = raw.strip()
            if not item:
                continue
            if any(ch in item for ch in ("\r", "\n", "\x00")):
                raise ValueError("filter patterns cannot contain newline or NUL characters")
            if item not in cleaned:
                cleaned.append(item)
        return cleaned


class ModelSettings(BaseModel):
    """Which review model is used and how it is served."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "ollama"
    model_name: str = "openrabbit-reviewer-v1"
    base_model: str = "qwen2.5-coder:7b-instruct"
    base_url: str | None = None
    api_key_env: str = "OPENAI_API_KEY"

    @field_validator("provider")
    @classmethod
    def _normalize_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if not provider:
            raise ValueError("provider must be a non-empty provider name")
        return provider

    @field_validator("base_url")
    @classmethod
    def _normalize_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        stripped = value.strip().rstrip("/")
        if stripped and not stripped.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        return stripped or None

    @field_validator("api_key_env")
    @classmethod
    def _non_empty_api_key_env(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("api_key_env must be a non-empty environment variable name")
        return value

    @model_validator(mode="after")
    def _validate_provider_shape(self) -> ModelSettings:
        if self.provider == "ollama":
            if self.base_url is not None:
                raise ValueError("model.base_url is not supported for provider 'ollama'")
        elif self.provider == "openai":
            if self.base_url is not None:
                raise ValueError("model.base_url is only supported for OpenAI-compatible providers")
        elif self.provider in {"anthropic", "gemini", "vllm", "litellm"}:
            return self
        else:
            if not self.base_url:
                raise ValueError(
                    "model.base_url is required for custom OpenAI-compatible providers"
                )
        return self


class PollingSettings(BaseModel):
    """Polling configuration for the GitHub watcher."""

    model_config = ConfigDict(extra="forbid")

    interval_seconds: int = Field(default=60, ge=5, le=3600)
    max_concurrent_reviews: int = Field(default=1, ge=1, le=16)
    review_cooldown_seconds: int = Field(default=0, ge=0, le=86400)
    max_changed_files: int | None = Field(default=None, ge=1, le=1000)


_POLICY_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_POLICY_VAR_KEYS = frozenset(
    {
        "reponame",
        "repo_name",
        "repofullname",
        "repo_full_name",
        "owner",
        "defaultbranch",
        "default_branch",
        "vars",
    }
)


def parse_owner_repo(value: str, *, field_name: str = "repository") -> tuple[str, str]:
    """Validate and split an ``owner/repo`` handle without control characters."""
    stripped = value.strip()
    if any(ch in stripped for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{field_name} cannot contain control characters")
    if stripped.count("/") != 1 or not all(part.strip() for part in stripped.split("/")):
        raise ValueError(f"{field_name} must be in 'owner/repo' form")
    owner, repo = (part.strip() for part in stripped.split("/"))
    return (owner, repo)


def validate_policy_vars_map(
    values: Mapping[str, str],
    *,
    field_name: str = "repository.policy_vars",
) -> dict[str, str]:
    """Validate custom policy template variables against reserved keys and control chars."""
    cleaned: dict[str, str] = {}
    for raw_key, raw_val in values.items():
        key = str(raw_key).strip()
        if not _POLICY_VAR_KEY_RE.fullmatch(key):
            raise ValueError(f"{field_name} key {raw_key!r} must be an ASCII identifier")
        if key.lower() in _RESERVED_POLICY_VAR_KEYS:
            raise ValueError(f"{field_name} key {key!r} conflicts with a built-in policy variable")
        if not isinstance(raw_val, str):
            raise ValueError(f"{field_name}[{key!r}] must be a string")
        if any(ch in raw_val for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"{field_name}[{key!r}] cannot contain newline or NUL characters")
        cleaned[key] = raw_val
    return cleaned


class RepositorySettings(BaseModel):
    """Target repository and central Policy Repo inheritance configuration."""

    model_config = ConfigDict(extra="forbid")

    target: str | None = None
    policy_repo: str | None = None
    policy_ref: str | None = None
    policy_path: str | None = None
    policy_vars: dict[str, str] = Field(default_factory=dict)

    @field_validator("target")
    @classmethod
    def _validate_owner_repo(cls, value: str | None) -> str | None:
        if value is None:
            return value
        owner, repo = parse_owner_repo(value, field_name="repository.target")
        return f"{owner}/{repo}"

    @field_validator("policy_repo")
    @classmethod
    def _validate_policy_repo(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or stripped.lower() == "none":
            return None
        owner, repo = parse_owner_repo(stripped, field_name="repository.policy_repo")
        return f"{owner}/{repo}"

    @field_validator("policy_ref", "policy_path")
    @classmethod
    def _validate_optional_policy_locator(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or stripped.lower() == "none":
            return None
        if any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("policy repository locator cannot contain control characters")
        return stripped

    @field_validator("policy_vars")
    @classmethod
    def _validate_policy_vars(cls, values: dict[str, str]) -> dict[str, str]:
        return validate_policy_vars_map(values, field_name="repository.policy_vars")

    @model_validator(mode="after")
    def _validate_exclusive_policy_source(self) -> Self:
        if self.policy_repo is not None and self.policy_path is not None:
            raise ValueError(
                "Specify either repository.policy_repo or repository.policy_path, not both"
            )
        return self

    @property
    def policy_inheritance_explicitly_cleared(self) -> bool:
        """Return ``True`` when policy inheritance was explicitly cleared on this repo."""
        explicit_locator = (
            "policy_repo" in self.model_fields_set or "policy_path" in self.model_fields_set
        )
        return explicit_locator and self.policy_repo is None and self.policy_path is None


class GithubSettings(BaseModel):
    """GitHub credentials and behavior knobs.

    ``token`` may be set directly in YAML (not recommended), via the named
    ``token_env`` variable, or via the explicit override
    ``OPENRABBIT_GITHUB__TOKEN``. Resolution order is handled in the loader.
    GitHub App authentication can also be configured via ``app_id``,
    ``installation_id``, ``private_key_env``, and ``private_key_path``, or
    provisioned automatically into ``.openrabbit/github_app.json``.
    """

    model_config = ConfigDict(extra="forbid")

    token: str | None = None
    token_env: str = "GITHUB_TOKEN"
    app_id: int | None = Field(default=None, ge=1)
    installation_id: int | None = Field(default=None, ge=1)
    private_key_env: str = "GITHUB_APP_PRIVATE_KEY"
    private_key_path: str | None = None

    @field_validator("token_env", "private_key_env")
    @classmethod
    def _non_empty_token_env(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("environment variable name must be non-empty")
        return value.strip()

    @field_validator("private_key_path")
    @classmethod
    def _normalize_private_key_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


DEFAULT_WEBHOOK_EVENTS = ("ping", "pull_request", "issue_comment")
GITHUB_APP_WEBHOOK_EVENTS = (
    "ping",
    "pull_request",
    "issue_comment",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_review_thread",
    "check_run",
    "check_suite",
    "installation",
    "installation_repositories",
    "push",
)
_SUPPORTED_WEBHOOK_EVENTS = frozenset(GITHUB_APP_WEBHOOK_EVENTS)
_ENVIRONMENT_VARIABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class WebhookSettings(BaseModel):
    """Security and intake limits for optional GitHub webhook mode."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    secret_env: str = "GITHUB_WEBHOOK_SECRET"
    allowed_events: list[str] = Field(default_factory=lambda: list(DEFAULT_WEBHOOK_EVENTS))
    max_payload_bytes: int = Field(default=1_048_576, ge=1_024, le=10_485_760)

    @field_validator("secret_env")
    @classmethod
    def _validate_secret_env(cls, value: str) -> str:
        stripped = value.strip()
        if not _ENVIRONMENT_VARIABLE_RE.fullmatch(stripped):
            raise ValueError("webhook.secret_env must be a valid environment variable name")
        if stripped.startswith("OPENRABBIT_"):
            raise ValueError("webhook.secret_env cannot use the reserved OPENRABBIT_ prefix")
        return stripped

    @field_validator("allowed_events")
    @classmethod
    def _validate_allowed_events(cls, values: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(value.strip().lower() for value in values if value.strip()))
        unsupported = sorted(set(normalized) - _SUPPORTED_WEBHOOK_EVENTS)
        if unsupported:
            raise ValueError(f"unsupported GitHub webhook events: {', '.join(unsupported)}")
        return normalized

    @model_validator(mode="after")
    def _require_enabled_event(self) -> Self:
        if self.enabled and not self.allowed_events:
            raise ValueError("enabled webhook mode requires at least one allowed event")
        return self


class MemorySettings(BaseModel):
    """Local PR memory settings.

    Memory is local-first and stores only derived review metadata. The default
    path is resolved beside the repository config by :class:`Settings`.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    path: str | None = None
    learnings_enabled: bool = True

    @field_validator("path")
    @classmethod
    def _normalise_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


_QUALITY_TOOLS = {"ruff", "mypy", "pytest", "bandit", "semgrep", "eslint", "npm-test"}


class QualitySettings(BaseModel):
    """Safe local quality tools executed alongside model review."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    auto_detect: bool = True
    tools: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=120, ge=1, le=1800)
    max_output_chars: int = Field(default=20000, ge=1000, le=1000000)
    max_diagnostics: int = Field(default=100, ge=1, le=500)

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            tool = value.strip().lower().replace("_", "-")
            if tool not in _QUALITY_TOOLS:
                raise ValueError(f"unsupported quality tool: {value}")
            if tool not in normalized:
                normalized.append(tool)
        return normalized


class McpServerSettings(BaseModel):
    """One explicitly configured MCP server endpoint."""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: Literal["stdio", "streamable-http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    auth_token_env: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    allowed_resources: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=10, ge=1, le=120)

    @field_validator("name")
    @classmethod
    def _non_empty_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("MCP server name must be non-empty")
        return stripped

    @field_validator("command", "url")
    @classmethod
    def _normalise_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("auth_token_env")
    @classmethod
    def _validate_auth_token_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", stripped):
            raise ValueError(
                "auth_token_env must be an environment variable identifier (e.g. MCP_BEARER_TOKEN)"
            )
        return stripped

    @field_validator("allowed_tools", "allowed_resources", "args")
    @classmethod
    def _normalise_text_list(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(value.strip() for value in values if value.strip()))

    @model_validator(mode="after")
    def _validate_transport_shape(self) -> Self:
        if self.transport == "stdio" and not self.command:
            raise ValueError("stdio MCP servers require command")
        if self.transport == "streamable-http":
            if not self.url:
                raise ValueError("streamable-http MCP servers require url")
            if not self.url.startswith(("http://", "https://")):
                raise ValueError("MCP server url must start with http:// or https://")
        return self


class McpConnectorSettings(BaseModel):
    """Runtime configuration for MCP-backed knowledge connectors."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    servers: list[McpServerSettings] = Field(default_factory=list)
    max_items: int = Field(default=8, ge=1, le=50)
    timeout_seconds: int = Field(default=10, ge=1, le=120)


class WebSearchConnectorSettings(BaseModel):
    """Configuration for opt-in web search through an MCP server."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    mcp_server: str | None = None
    allow_private_code_queries: bool = False
    max_items: int = Field(default=5, ge=1, le=20)

    @field_validator("mcp_server")
    @classmethod
    def _normalise_mcp_server(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class MultiRepoReferenceSettings(BaseModel):
    """One explicitly allowed repository used for optional context."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    path: str | None = None
    repo: str | None = None

    @field_validator("name", "path", "repo")
    @classmethod
    def _normalise_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("repo")
    @classmethod
    def _validate_repo_handle(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.count("/") != 1 or not all(part.strip() for part in value.split("/")):
            raise ValueError("multi_repo repositories must use owner/repo form")
        return value

    @model_validator(mode="after")
    def _validate_source(self) -> Self:
        if not self.path and not self.repo:
            raise ValueError("multi_repo repositories require path or repo")
        return self


class MultiRepoConnectorSettings(BaseModel):
    """Configuration for explicit multi-repository context loading."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    repositories: list[MultiRepoReferenceSettings] = Field(default_factory=list)
    max_items: int = Field(default=8, ge=1, le=50)


class IssueTrackerConnectorSettings(BaseModel):
    """Shared settings for Jira and Linear connector health."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    base_url: str | None = None
    token_env: str
    write_enabled: bool = False
    managed_comments: bool = True
    max_items: int = Field(default=8, ge=1, le=50)

    @field_validator("base_url")
    @classmethod
    def _normalise_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip().rstrip("/")
        if stripped and not stripped.startswith(("http://", "https://")):
            raise ValueError("connector base_url must start with http:// or https://")
        return stripped or None

    @field_validator("token_env")
    @classmethod
    def _non_empty_token_env(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("connector token_env must be a non-empty environment variable name")
        return stripped


class JiraConnectorSettings(IssueTrackerConnectorSettings):
    """Jira connector settings with Jira's default token env name."""

    token_env: str = "JIRA_API_TOKEN"


class LinearConnectorSettings(IssueTrackerConnectorSettings):
    """Linear connector settings with Linear's default token env name."""

    token_env: str = "LINEAR_API_KEY"


class KnowledgeConnectorsSettings(BaseModel):
    """Optional connector settings grouped under ``knowledge.connectors``."""

    model_config = ConfigDict(extra="forbid")

    mcp: McpConnectorSettings = McpConnectorSettings()
    web_search: WebSearchConnectorSettings = WebSearchConnectorSettings()
    multi_repo: MultiRepoConnectorSettings = MultiRepoConnectorSettings()
    jira: JiraConnectorSettings = JiraConnectorSettings()
    linear: LinearConnectorSettings = LinearConnectorSettings()


class KnowledgeSettings(BaseModel):
    """Optional knowledge-source configuration."""

    model_config = ConfigDict(extra="forbid")

    connectors: KnowledgeConnectorsSettings = KnowledgeConnectorsSettings()


ApprovabilityInvocation = Literal["automatic_with_file", "always", "manual", "off"]
ApprovabilityMode = Literal["permissive", "strict"]
ApprovabilityConclusion = Literal["neutral", "failure"]
ApprovabilityMinSeverity = Literal["low", "medium", "high", "critical", "off"]


class ApprovabilitySettings(BaseModel):
    """Configuration for the OpenRabbit Approvability policy engine (OP-187)."""

    model_config = ConfigDict(extra="forbid")

    invocation: ApprovabilityInvocation = "automatic_with_file"
    mode: ApprovabilityMode = "permissive"
    preview: bool = False
    conclusion: ApprovabilityConclusion = "neutral"
    min_blocking_severity: ApprovabilityMinSeverity = "medium"
    auto_rerun: bool = True


class PersonalAuthorOverrides(BaseModel):
    """Per-author personal review preferences layered over repository defaults (OP-190)."""

    model_config = ConfigDict(extra="forbid")

    correctness: PersonalCorrectnessChoice = "repo_default"
    check_run_agents: PersonalCheckRunAgentsChoice = "repo_default"
    detection_mode: PersonalDetectionModeChoice = "repo_default"
    min_comment_severity: PersonalMinSeverityChoice = "repo_default"
    review_draft_prs: PersonalToggleChoice = "repo_default"
    auto_merge_fix_prs: PersonalToggleChoice = "repo_default"
    summarize_prs_on_github: PersonalToggleChoice = "repo_default"

    @field_validator("correctness", mode="before")
    @classmethod
    def _coerce_correctness_choice(cls, value: object) -> object:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == "always_on":
                return "automatic"
            return lowered
        return value

    @field_validator("check_run_agents", mode="before")
    @classmethod
    def _coerce_cra_choice(cls, value: object) -> object:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == "always_on":
                return "always"
            return lowered
        return value

    @field_validator("detection_mode", "min_comment_severity", mode="before")
    @classmethod
    def _coerce_lower_choice(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator(
        "review_draft_prs",
        "auto_merge_fix_prs",
        "summarize_prs_on_github",
        mode="before",
    )
    @classmethod
    def _coerce_toggle_choice(cls, value: object) -> object:
        if isinstance(value, bool):
            return "on" if value else "off"
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == "always_on":
                return "on"
            return lowered
        return value


class WorkspaceDefaultsSettings(BaseModel):
    """Organization/workspace-wide default review, policy, and personal settings (OP-190)."""

    model_config = ConfigDict(extra="forbid")

    review: ReviewSettings = ReviewSettings()
    approvability: ApprovabilitySettings = ApprovabilitySettings()
    policy_repo: str | None = None
    policy_ref: str | None = None
    personal_overrides: dict[str, PersonalAuthorOverrides] = Field(default_factory=dict)

    @field_validator("policy_repo")
    @classmethod
    def _validate_workspace_policy_repo(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or stripped.lower() == "none":
            return None
        owner, repo = parse_owner_repo(stripped, field_name="workspace.policy_repo")
        return f"{owner}/{repo}"

    @field_validator("policy_ref")
    @classmethod
    def _validate_workspace_policy_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or stripped.lower() == "none":
            return None
        if any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("workspace.policy_ref cannot contain control characters")
        return stripped

    @field_validator("personal_overrides")
    @classmethod
    def _normalise_personal_override_logins(
        cls,
        values: dict[str, PersonalAuthorOverrides],
    ) -> dict[str, PersonalAuthorOverrides]:
        normalized: dict[str, PersonalAuthorOverrides] = {}
        for raw_login, prefs in values.items():
            login = str(raw_login).strip().lower()
            if not login or any(ch in login for ch in ("\r", "\n", "\x00", "/")):
                raise ValueError(f"Invalid GitHub login in personal_overrides: {raw_login!r}")
            if login in normalized:
                raise ValueError(
                    f"Duplicate case-insensitive GitHub login in personal_overrides: {raw_login!r}"
                )
            normalized[login] = prefs
        return normalized


class StorageSettings(BaseModel):
    """Dual SQLite/PostgreSQL persistence configuration."""

    model_config = ConfigDict(extra="forbid")

    backend: Literal["sqlite", "postgres"] = "sqlite"
    sqlite_path: str | None = None
    postgres_dsn_env: str = "OPENRABBIT_POSTGRES_DSN"

    @field_validator("sqlite_path")
    @classmethod
    def _normalise_sqlite_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("postgres_dsn_env")
    @classmethod
    def _non_empty_dsn_env(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("storage.postgres_dsn_env must be non-empty")
        return stripped


QualityGateGrade = Literal["A", "B", "C", "D", "E", "F"]


class QualityGateSettings(BaseModel):
    """Configurable SonarQube / CodeAnt style A-F blocking Quality Gate policy (OP-201)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    blocking: bool = True
    min_overall_grade: QualityGateGrade = "C"
    min_security_grade: QualityGateGrade = "B"
    min_reliability_grade: QualityGateGrade = "C"
    min_maintainability_grade: QualityGateGrade = "C"
    min_duplication_grade: QualityGateGrade = "C"
    max_critical_findings: int | None = Field(default=0, ge=0)
    max_high_findings: int | None = Field(default=0, ge=0)
    max_medium_findings: int | None = Field(default=None, ge=0)
    max_security_findings: int | None = Field(default=None, ge=0)
    max_duplication_pct: float | None = Field(default=10.0, ge=0.0, le=100.0)
    require_tools_pass: bool = True

    @field_validator(
        "min_overall_grade",
        "min_security_grade",
        "min_reliability_grade",
        "min_maintainability_grade",
        "min_duplication_grade",
        mode="before",
    )
    @classmethod
    def _normalise_grade_letter(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value


DigestCadence = Literal["daily", "weekly", "biweekly", "monthly"]


class DigestSettings(BaseModel):
    """Scheduled DORA, PR velocity, and Executive Status Slack/Discord digest settings (OP-205).

    Webhook URLs carry embedded bearer secrets and are strictly resolved from
    the configured environment variable names, never stored inline in YAML.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    cadence: DigestCadence = "weekly"
    day_of_week: int = Field(default=0, ge=0, le=6)
    hour_utc: int = Field(default=9, ge=0, le=23)
    slack_webhook_url_env: str = "OPENRABBIT_SLACK_WEBHOOK_URL"
    discord_webhook_url_env: str = "OPENRABBIT_DISCORD_WEBHOOK_URL"
    include_dora: bool = True
    include_pr_velocity: bool = True
    include_executive_status: bool = True
    allow_private_hosts: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)

    @field_validator("cadence", mode="before")
    @classmethod
    def _normalise_cadence(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("slack_webhook_url_env", "discord_webhook_url_env")
    @classmethod
    def _validate_webhook_env_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("digest webhook_url_env must be a non-empty environment variable name")
        if stripped.startswith(("http://", "https://")):
            raise ValueError(
                "digest webhook_url_env must be an environment variable name, not a literal URL"
            )
        return stripped


PlatformRole = Literal["owner", "admin", "reviewer", "viewer"]
ApiKeyScope = Literal[
    "reviews:read",
    "reviews:write",
    "settings:read",
    "settings:write",
    "analytics:read",
    "approvability:write",
    "security:read",
    "admin:manage",
]

ALL_API_KEY_SCOPES: tuple[ApiKeyScope, ...] = (
    "reviews:read",
    "reviews:write",
    "settings:read",
    "settings:write",
    "analytics:read",
    "approvability:write",
    "security:read",
    "admin:manage",
)


class PlatformAuthSettings(BaseModel):
    """Authentication, GitHub OAuth, RBAC, and session configuration for Web Platform (OP-207).

    Secrets (OAuth client secret and local operator bootstrap token) are strictly
    resolved from environment variable names and never stored inline in YAML.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    github_oauth_client_id: str | None = None
    github_oauth_client_secret_env: str = "OPENRABBIT_GITHUB_OAUTH_CLIENT_SECRET"
    bootstrap_token_env: str = "OPENRABBIT_PLATFORM_BOOTSTRAP_TOKEN"
    bootstrap_admin_logins: list[str] = Field(default_factory=list)
    allowed_github_orgs: list[str] = Field(default_factory=list)
    default_oauth_role: PlatformRole = "viewer"
    session_ttl_hours: int = Field(default=168, ge=1, le=2160)
    cookie_secure: bool = True
    allowed_origins: list[str] = Field(default_factory=list)
    sqlite_path: str | None = None

    @field_validator("github_oauth_client_id", "sqlite_path")
    @classmethod
    def _validate_optional_clean_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("platform_auth text fields cannot contain control characters")
        return stripped

    @field_validator("github_oauth_client_secret_env", "bootstrap_token_env")
    @classmethod
    def _validate_secret_env_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or any(ch in stripped for ch in ("\r", "\n", "\x00")):
            raise ValueError("platform_auth secret env name must be non-empty")
        return stripped

    @field_validator("bootstrap_admin_logins", "allowed_github_orgs")
    @classmethod
    def _normalise_identity_lists(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in values:
            item = raw.strip().lower()
            if not item:
                continue
            if any(ch in item for ch in ("\r", "\n", "\x00", "/")):
                raise ValueError("GitHub login/org entries cannot contain slashes or control chars")
            if item not in cleaned:
                cleaned.append(item)
        return cleaned

    @field_validator("allowed_origins")
    @classmethod
    def _normalise_allowed_origins(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in values:
            item = raw.strip().rstrip("/")
            if not item:
                continue
            if any(ch in item for ch in ("\r", "\n", "\x00")):
                raise ValueError("allowed_origins cannot contain control characters")
            if not item.startswith(("http://", "https://")):
                raise ValueError("allowed_origins entries must start with http:// or https://")
            if item not in cleaned:
                cleaned.append(item)
        return cleaned
