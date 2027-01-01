"""MCP JSON-RPC 2.0 protocol dispatcher and OpenRabbit tool handlers (OP-223)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agents.models import Finding, Severity
from api.v1.analytics_routes import LazyAnalyticsStoreHolder
from api.v1.inspector_routes import InspectorNotFoundError, LazyInspectorStoreHolder
from api.v1.learnings_routes import LazyLearningsStoreHolder
from api.v1.security_routes import LazySecurityStoreHolder
from cli.commands.agent_handoff import build_agent_handoff_report
from cli.commands.review import run_local_review
from configs import ApiKeyScope, Settings
from configs.schema import parse_owner_repo
from github_.inline_comments import normalize_repo_path
from github_.local_diff import LocalDiffError, LocalDiffMode
from rag.code_graph import CodeGraphStore
from security_engine.quality_gates import QualityGatePolicy, evaluate_quality_gate
from security_engine.secrets import redact_secrets_in_text

if TYPE_CHECKING:
    from api.auth import AuthenticatedPrincipal

MCP_LATEST_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
MAX_BATCH_REQUESTS = 20

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603
MCP_FORBIDDEN_ERROR = -32003

LocalReviewCallable = Callable[..., Awaitable[dict[str, object]]]


def _package_version() -> str:
    try:
        return version("openrabbit")
    except PackageNotFoundError:
        return "2.4.0"


@dataclass(frozen=True)
class McpToolDefinition:
    """Declarative metadata and RBAC scope requirement for one inbound MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    required_scope: ApiKeyScope
    read_only: bool = True

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }


OPENRABBIT_MCP_TOOLS: tuple[McpToolDefinition, ...] = (
    McpToolDefinition(
        name="review_local_changes",
        description=(
            "Run OpenRabbit's pre-PR review and coding-agent handoff on uncommitted "
            "working-tree changes ('local'), staged index changes ('staged'), or a "
            "branch diff ('branch'). Returns repair tasks, Quality Gate grades, and "
            "a verification loop brief."
        ),
        required_scope="reviews:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["local", "staged", "branch"],
                    "default": "local",
                    "description": "Local Git diff mode to inspect.",
                },
                "base_ref": {
                    "type": "string",
                    "description": "Base Git revision when mode is 'branch' (e.g. 'main').",
                },
                "min_severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "critical"],
                    "description": "Optional minimum severity filter for repair tasks.",
                },
                "include_untracked": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include untracked non-ignored files in 'local' mode.",
                },
                "run_agents": {
                    "type": "boolean",
                    "default": True,
                    "description": "Run configured review agents and preflight scanners.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional local repository path (stdio transport only).",
                },
            },
        },
    ),
    McpToolDefinition(
        name="get_pr_findings",
        description=(
            "Fetch the Deep PR Review Inspector report for a pull request, including "
            "Walkthrough v2 summary, Mermaid sequence diagram, Ticket Compliance, "
            "Check Runs, and inline findings with AI fix prompts."
        ),
        required_scope="reviews:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["repository", "pr_number"],
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Repository full name in 'owner/repo' format.",
                },
                "pr_number": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Pull request number.",
                },
                "unresolved_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return only unresolved review threads.",
                },
                "min_severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "critical"],
                    "description": "Optional minimum severity filter.",
                },
            },
        },
    ),
    McpToolDefinition(
        name="evaluate_quality_gate",
        description=(
            "Evaluate OpenRabbit's A-F Blocking Quality Gate scorecard and OWASP Top 10 "
            "2021 / MITRE CWE / AICPA SOC2 compliance posture for a repository or a "
            "candidate list of findings."
        ),
        required_scope="security:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["repository"],
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Repository full name in 'owner/repo' format.",
                },
                "total_changed_lines": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional changed line count for duplication density.",
                },
                "findings": {
                    "type": "array",
                    "description": "Optional ad-hoc findings to evaluate against repo policy.",
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["file", "severity", "title"],
                        "properties": {
                            "file": {"type": "string"},
                            "line": {"type": "integer", "minimum": 0},
                            "severity": {
                                "type": "string",
                                "enum": ["low", "medium", "high", "critical"],
                            },
                            "category": {"type": "string"},
                            "title": {"type": "string"},
                            "reason": {"type": "string"},
                            "suggestion": {"type": "string"},
                        },
                    },
                },
            },
        },
    ),
    McpToolDefinition(
        name="query_code_graph",
        description=(
            "Query OpenRabbit's 12-language AST CodeGraph for symbol definitions and "
            "multi-hop caller, callee, and module-importer ripple effects."
        ),
        required_scope="reviews:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["repository", "symbol"],
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Repository full name in 'owner/repo' format.",
                },
                "symbol": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Symbol or function/class name to trace.",
                },
                "max_hops": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5,
                    "default": 2,
                    "description": "Maximum caller/callee traversal depth (1-5).",
                },
            },
        },
    ),
    McpToolDefinition(
        name="get_dora_status",
        description=(
            "Retrieve Executive Status workstreams, 7-category engineering focus "
            "breakdown, Release Ref window summaries, 4-key DORA metrics, and PR "
            "review velocity for a repository."
        ),
        required_scope="analytics:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["repository"],
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Repository full name in 'owner/repo' format.",
                },
                "effort_mode": {
                    "type": "string",
                    "enum": ["all", "shipped"],
                    "default": "shipped",
                    "description": "Effort attribution mode ('shipped' or 'all').",
                },
                "area_filter": {
                    "type": "string",
                    "description": "Optional workstream area filter.",
                },
            },
        },
    ),
    McpToolDefinition(
        name="list_repo_learnings",
        description=(
            "List repository review learnings and adaptive reaction-feedback "
            "confidence multipliers so coding agents follow repository conventions."
        ),
        required_scope="reviews:read",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["repository"],
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Repository full name in 'owner/repo' format.",
                },
                "active_only": {
                    "type": "boolean",
                    "default": True,
                    "description": "Return only active repository learnings.",
                },
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "Optional substring filter.",
                },
            },
        },
    ),
)

_TOOLS_BY_NAME: dict[str, McpToolDefinition] = {tool.name: tool for tool in OPENRABBIT_MCP_TOOLS}
_SEVERITY_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3, "critical": 4}


def _jsonrpc_result(req_id: str | int | None, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: str | int | None,
    code: int,
    message: str,
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": redact_secrets_in_text(message)},
    }


def _canonical_repo(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("'repository' must be a non-empty 'owner/repo' string.")
    owner, repo = parse_owner_repo(raw.strip(), field_name="repository")
    return f"{owner}/{repo}"


def _scrub_json_tree(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets_in_text(value)
    if isinstance(value, Mapping):
        return {str(k): _scrub_json_tree(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub_json_tree(item) for item in value]
    return value


class OpenRabbitMcpDispatcher:
    """Stateless JSON-RPC 2.0 MCP request router backed by OpenRabbit stores."""

    def __init__(
        self,
        settings: Settings,
        *,
        inspector_holder: LazyInspectorStoreHolder | None = None,
        security_holder: LazySecurityStoreHolder | None = None,
        analytics_holder: LazyAnalyticsStoreHolder | None = None,
        learnings_holder: LazyLearningsStoreHolder | None = None,
        local_review_runner: LocalReviewCallable | None = None,
        allow_custom_workspace: bool = False,
    ) -> None:
        self.settings = settings
        self._inspector_holder = inspector_holder or LazyInspectorStoreHolder(settings)
        self._security_holder = security_holder or LazySecurityStoreHolder(settings)
        self._analytics_holder = analytics_holder or LazyAnalyticsStoreHolder(settings)
        self._learnings_holder = learnings_holder or LazyLearningsStoreHolder(settings)
        self._local_review_runner = local_review_runner or run_local_review
        self._allow_custom_workspace = allow_custom_workspace

    def visible_tools(
        self,
        principal: AuthenticatedPrincipal | None = None,
    ) -> list[McpToolDefinition]:
        if principal is None:
            return list(OPENRABBIT_MCP_TOOLS)
        return [tool for tool in OPENRABBIT_MCP_TOOLS if principal.has_scope(tool.required_scope)]

    async def dispatch_payload(
        self,
        payload: Any,
        *,
        principal: AuthenticatedPrincipal | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Process a single JSON-RPC 2.0 message or bounded batch array."""
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Empty JSON-RPC batch.")
            if len(payload) > MAX_BATCH_REQUESTS:
                return _jsonrpc_error(
                    None,
                    JSONRPC_INVALID_REQUEST,
                    f"JSON-RPC batch exceeds limit of {MAX_BATCH_REQUESTS} messages.",
                )
            responses: list[dict[str, Any]] = []
            for item in payload:
                single = await self._dispatch_one(item, principal=principal)
                if single is not None:
                    responses.append(single)
            return responses if responses else None

        return await self._dispatch_one(payload, principal=principal)

    async def _dispatch_one(
        self,
        message: Any,
        *,
        principal: AuthenticatedPrincipal | None,
    ) -> dict[str, Any] | None:
        if not isinstance(message, Mapping):
            return _jsonrpc_error(
                None, JSONRPC_INVALID_REQUEST, "JSON-RPC message must be an object."
            )

        has_id = "id" in message
        raw_id = message.get("id")
        if (
            has_id
            and raw_id is not None
            and (isinstance(raw_id, bool) or not isinstance(raw_id, str | int))
        ):
            return _jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "JSON-RPC 'id' must be a string, integer, or null.",
            )
        req_id: str | int | None = raw_id if isinstance(raw_id, str | int) else None

        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_REQUEST, "Unsupported jsonrpc version; expected '2.0'."
            )

        method = message.get("method")
        if not isinstance(method, str) or not method.strip():
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_REQUEST, "JSON-RPC 'method' must be a non-empty string."
            )

        raw_params = message.get("params")
        if raw_params is not None and not isinstance(raw_params, Mapping):
            if not has_id:
                return None
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_PARAMS, "JSON-RPC 'params' must be an object when present."
            )
        params: Mapping[str, Any] = raw_params or {}

        # Notifications carry no 'id' and must never emit a response frame.
        if not has_id:
            return None

        if method == "initialize":
            client_version = str(params.get("protocolVersion") or "").strip()
            negotiated = (
                client_version
                if client_version in SUPPORTED_PROTOCOL_VERSIONS
                else MCP_LATEST_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "openrabbit-mcp",
                        "version": _package_version(),
                    },
                    "instructions": (
                        "OpenRabbit Inbound MCP Server. Use review_local_changes before "
                        "opening PRs, query_code_graph to inspect caller/callee blast radius, "
                        "evaluate_quality_gate to check A-F security/quality thresholds, and "
                        "list_repo_learnings to honor repository conventions."
                    ),
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            tools = [t.to_mcp_dict() for t in self.visible_tools(principal)]
            return _jsonrpc_result(req_id, {"tools": tools})

        if method == "tools/call":
            return await self._handle_tool_call(req_id, params, principal=principal)

        return _jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Unknown MCP method: {method}")

    async def _handle_tool_call(
        self,
        req_id: str | int | None,
        params: Mapping[str, Any],
        *,
        principal: AuthenticatedPrincipal | None,
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_PARAMS, "tools/call requires a string 'name'."
            )
        tool = _TOOLS_BY_NAME.get(tool_name.strip())
        if tool is None:
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_PARAMS, f"Unknown OpenRabbit MCP tool: {tool_name!r}"
            )
        if principal is not None and not principal.has_scope(tool.required_scope):
            return _jsonrpc_error(
                req_id,
                MCP_FORBIDDEN_ERROR,
                f"Scope '{tool.required_scope}' is required to call '{tool.name}'.",
            )
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, Mapping):
            return _jsonrpc_error(
                req_id, JSONRPC_INVALID_PARAMS, "tools/call 'arguments' must be an object."
            )
        arguments: Mapping[str, Any] = raw_args or {}

        viewer_login = principal.user.login if principal is not None else "local-operator"
        try:
            structured = await self._invoke_tool(tool.name, arguments, viewer=viewer_login)
        except (ValueError, LocalDiffError, InspectorNotFoundError) as exc:
            err_payload = {"error": redact_secrets_in_text(str(exc)), "tool": tool.name}
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(err_payload, indent=2)}],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            )
        except Exception as exc:
            return _jsonrpc_error(
                req_id,
                JSONRPC_INTERNAL_ERROR,
                f"Tool '{tool.name}' execution failed ({type(exc).__name__}).",
            )

        scrubbed = _scrub_json_tree(structured)
        return _jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(scrubbed, indent=2, sort_keys=True),
                    }
                ],
                "structuredContent": scrubbed,
                "isError": False,
            },
        )

    async def _invoke_tool(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        *,
        viewer: str,
    ) -> dict[str, Any]:
        if tool_name == "review_local_changes":
            return await self._tool_review_local_changes(args)
        if tool_name == "get_pr_findings":
            return self._tool_get_pr_findings(args, viewer=viewer)
        if tool_name == "evaluate_quality_gate":
            return self._tool_evaluate_quality_gate(args)
        if tool_name == "query_code_graph":
            return self._tool_query_code_graph(args)
        if tool_name == "get_dora_status":
            return self._tool_get_dora_status(args)
        if tool_name == "list_repo_learnings":
            return self._tool_list_repo_learnings(args)
        raise ValueError(f"Unsupported tool: {tool_name}")

    async def _tool_review_local_changes(self, args: Mapping[str, Any]) -> dict[str, Any]:
        raw_mode = str(args.get("mode") or "local").strip().lower()
        if raw_mode not in {"local", "staged", "branch"}:
            raise ValueError("'mode' must be one of: 'local', 'staged', 'branch'.")
        base_ref_raw = args.get("base_ref")
        base_ref = str(base_ref_raw).strip() if isinstance(base_ref_raw, str) else None
        include_untracked = bool(args.get("include_untracked", True))
        run_agents = bool(args.get("run_agents", True))

        min_sev_raw = args.get("min_severity")
        min_sev: str | None = None
        if min_sev_raw is not None:
            cleaned_sev = str(min_sev_raw).strip().lower()
            if cleaned_sev not in _SEVERITY_RANK:
                raise ValueError("'min_severity' must be low, medium, high, or critical.")
            min_sev = cleaned_sev

        custom_ws = args.get("workspace")
        if custom_ws is not None:
            if not self._allow_custom_workspace:
                raise ValueError(
                    "Custom 'workspace' paths are restricted to local stdio MCP sessions."
                )
            if not isinstance(custom_ws, str) or not custom_ws.strip():
                raise ValueError("'workspace' must be a non-empty directory path.")
            target_workspace = Path(custom_ws).expanduser().resolve()
        else:
            target_workspace = self.settings.resolved_workspace_root()

        summary = await self._local_review_runner(
            self.settings,
            local_mode=LocalDiffMode(raw_mode),
            base_ref=base_ref,
            workspace=target_workspace,
            include_untracked=include_untracked,
            run_agents=run_agents,
        )
        handoff = build_agent_handoff_report(summary, min_severity=min_sev)
        return {
            "handoff": handoff.as_dict(),
            "files_changed": summary.get("files_changed", 0),
            "hunks": summary.get("hunks", 0),
            "commits": summary.get("commits", 0),
            "skipped_paths_count": summary.get("skipped_paths_count", 0),
        }

    def _tool_get_pr_findings(self, args: Mapping[str, Any], *, viewer: str) -> dict[str, Any]:
        canonical = _canonical_repo(args.get("repository"))
        raw_pr = args.get("pr_number")
        if isinstance(raw_pr, bool) or not isinstance(raw_pr, int) or raw_pr < 1:
            raise ValueError("'pr_number' must be a positive integer.")
        unresolved_only = bool(args.get("unresolved_only", False))
        min_sev_raw = args.get("min_severity")
        min_rank = 1
        if min_sev_raw is not None:
            cleaned_sev = str(min_sev_raw).strip().lower()
            if cleaned_sev not in _SEVERITY_RANK:
                raise ValueError("'min_severity' must be low, medium, high, or critical.")
            min_rank = _SEVERITY_RANK[cleaned_sev]

        report = dict(self._inspector_holder.store.get_report(canonical, raw_pr, viewer=viewer))
        raw_findings = report.get("findings")
        if isinstance(raw_findings, list):
            filtered = []
            for item in raw_findings:
                if not isinstance(item, Mapping):
                    continue
                if unresolved_only and bool(item.get("resolved", False)):
                    continue
                sev_rank = _SEVERITY_RANK.get(str(item.get("severity") or "low").lower(), 1)
                if sev_rank < min_rank:
                    continue
                filtered.append(item)
            report["findings"] = filtered
            report["returned_findings_count"] = len(filtered)
        return report

    def _tool_evaluate_quality_gate(self, args: Mapping[str, Any]) -> dict[str, Any]:
        canonical = _canonical_repo(args.get("repository"))
        raw_findings = args.get("findings")
        if raw_findings is None:
            return dict(self._security_holder.store.get_posture(canonical))

        if not isinstance(raw_findings, list):
            raise ValueError("'findings' must be an array of finding objects when provided.")
        if len(raw_findings) > 200:
            raise ValueError("'findings' exceeds maximum of 200 items.")

        parsed_findings: list[Finding] = []
        for entry in raw_findings:
            if not isinstance(entry, Mapping):
                raise ValueError("Each entry in 'findings' must be an object.")
            sev_str = str(entry.get("severity") or "medium").strip().lower()
            if sev_str not in _SEVERITY_RANK:
                raise ValueError(f"Invalid finding severity: {sev_str!r}")
            raw_line = entry.get("line", 0)
            line_num = (
                int(raw_line)
                if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 0
                else 0
            )
            parsed_findings.append(
                Finding(
                    file=normalize_repo_path(str(entry.get("file") or "unknown")),
                    line=line_num,
                    severity=Severity[sev_str],
                    category=str(entry.get("category") or "security").strip().lower(),
                    title=str(entry.get("title") or "Finding").strip(),
                    reason=str(entry.get("reason") or entry.get("title") or "Finding").strip(),
                    suggestion=str(entry.get("suggestion") or "Address finding.").strip(),
                    confidence=0.9,
                )
            )

        raw_total = args.get("total_changed_lines")
        total_lines = (
            int(raw_total)
            if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0
            else None
        )
        posture = self._security_holder.store.get_posture(canonical)
        raw_policy = posture.get("policy")
        policy = (
            QualityGatePolicy(
                enabled=bool(raw_policy.get("enabled", True)),
                blocking=bool(raw_policy.get("blocking", True)),
                min_overall_grade=raw_policy.get("min_overall_grade", "C"),
                min_security_grade=raw_policy.get("min_security_grade", "B"),
                min_reliability_grade=raw_policy.get("min_reliability_grade", "C"),
                min_maintainability_grade=raw_policy.get("min_maintainability_grade", "C"),
                min_duplication_grade=raw_policy.get("min_duplication_grade", "C"),
                max_critical_findings=raw_policy.get("max_critical_findings", 0),
                max_high_findings=raw_policy.get("max_high_findings", 0),
                max_medium_findings=raw_policy.get("max_medium_findings"),
                max_security_findings=raw_policy.get("max_security_findings"),
                max_duplication_pct=raw_policy.get("max_duplication_pct", 10.0),
                require_tools_pass=bool(raw_policy.get("require_tools_pass", True)),
            )
            if isinstance(raw_policy, Mapping)
            else QualityGatePolicy.from_settings(self.settings.quality_gates)
        )
        evaluation = evaluate_quality_gate(
            parsed_findings,
            policy=policy,
            total_changed_lines=total_lines,
        )
        return {
            "repository": canonical,
            "mode": "ad_hoc_evaluation",
            "evaluation": evaluation.as_dict(),
        }

    def _tool_query_code_graph(self, args: Mapping[str, Any]) -> dict[str, Any]:
        canonical = _canonical_repo(args.get("repository"))
        symbol = args.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("'symbol' must be a non-empty string.")
        raw_hops = args.get("max_hops", 2)
        if isinstance(raw_hops, bool) or not isinstance(raw_hops, int) or not (1 <= raw_hops <= 5):
            raise ValueError("'max_hops' must be an integer between 1 and 5.")

        result = dict(
            self._learnings_holder.store.query_symbol_ripple(
                canonical,
                symbol.strip(),
                max_hops=raw_hops,
            )
        )
        # Fallback to workspace .openrabbit/code_graph.db when local CLI indexed the repo
        local_graph_db = self.settings.resolved_workspace_root() / ".openrabbit" / "code_graph.db"
        loaded_graph = (
            CodeGraphStore(local_graph_db).load() if not result.get("definitions") else None
        )
        if loaded_graph is not None:
            defs = loaded_graph.find_definitions(symbol.strip())
            if defs:
                callers = []
                callees = []
                importers = []
                for defn in defs[:5]:
                    for edge in loaded_graph.callers_of(
                        defn.name, target_path=defn.path, max_hops=raw_hops
                    ):
                        callers.append(
                            {
                                "hop": edge.hop,
                                "callee_name": edge.callee_name,
                                "caller": edge.caller.to_dict(),
                            }
                        )
                    for callee in loaded_graph.callees_of(defn, max_hops=raw_hops):
                        callees.append(callee.to_dict())
                    for imp in loaded_graph.importers_of(defn.path):
                        importers.append(
                            {"source_path": imp.source_path, "specifier": imp.specifier}
                        )
                return {
                    "repository": canonical,
                    "query": symbol.strip(),
                    "max_hops": raw_hops,
                    "source": "workspace_code_graph_db",
                    "definitions": [d.to_dict() for d in defs[:10]],
                    "callers": callers,
                    "callees": callees,
                    "importers": importers,
                }
        return result

    def _tool_get_dora_status(self, args: Mapping[str, Any]) -> dict[str, Any]:
        canonical = _canonical_repo(args.get("repository"))
        effort_raw = str(args.get("effort_mode") or "shipped").strip().lower()
        if effort_raw not in {"all", "shipped"}:
            raise ValueError("'effort_mode' must be 'all' or 'shipped'.")
        effort_mode: Literal["all", "shipped"] = "shipped" if effort_raw == "shipped" else "all"
        area_raw = args.get("area_filter")
        area_filter = (
            str(area_raw).strip() if isinstance(area_raw, str) and area_raw.strip() else None
        )
        return dict(
            self._analytics_holder.store.get_repository_analytics(
                canonical,
                effort_mode=effort_mode,
                area_filter=area_filter,
            )
        )

    def _tool_list_repo_learnings(self, args: Mapping[str, Any]) -> dict[str, Any]:
        canonical = _canonical_repo(args.get("repository"))
        active_only = bool(args.get("active_only", True))
        query = str(args.get("query") or "").strip().lower()
        store = self._learnings_holder.store
        learnings_data = store.list_learnings(canonical, active_only=active_only)
        raw_items = learnings_data.get("learnings", [])
        items = (
            [
                item
                for item in raw_items
                if isinstance(item, Mapping) and query in str(item.get("instruction") or "").lower()
            ]
            if (query and isinstance(raw_items, list))
            else (raw_items if isinstance(raw_items, list) else [])
        )
        feedback_data = store.get_feedback_summary(canonical)
        return {
            "repository": canonical,
            "learnings": items,
            "total_learnings": len(items),
            "feedback_multipliers": feedback_data.get("items", []),
        }


__all__ = [
    "JSONRPC_INTERNAL_ERROR",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_PARSE_ERROR",
    "MAX_BATCH_REQUESTS",
    "MCP_FORBIDDEN_ERROR",
    "MCP_LATEST_PROTOCOL_VERSION",
    "OPENRABBIT_MCP_TOOLS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpToolDefinition",
    "OpenRabbitMcpDispatcher",
]
