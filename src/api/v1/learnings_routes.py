"""Repository Learnings, Reaction Feedback Triage, and CodeGraph Explorer API (OP-217).

Exposes `/api/v1/learnings` endpoints backed directly by:
* :class:`memory.store.SQLitePullRequestMemory` for persistent repository review
  learnings CRUD (with automatic secret redaction).
* :class:`memory.reaction_learning.AdaptiveFeedbackStore` for Greptile-style
  ``+1`` / ``-1`` Laplace-smoothed confidence multipliers, automatic suppression
  promotion, and critical-security non-suppression guardrails.
* :class:`rag.code_graph.CodeGraph` for 12-language AST symbol search and
  multi-hop caller, callee, and module-importer ripple-effect exploration.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import parse_owner_repo
from configs.settings import Settings
from github_.inline_comments import OpenRabbitCommentMeta, normalize_repo_path
from memory.models import LearningMemoryRecord
from memory.reaction_learning import AdaptiveFeedbackStore
from memory.store import SQLitePullRequestMemory
from rag.code_graph import CodeGraph, ImportEdge, SymbolNode
from security_engine.secrets import redact_secrets_in_text

FEEDBACK_CATEGORIES: tuple[str, ...] = (
    "security",
    "bug",
    "architecture",
    "performance",
    "tests",
    "style",
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


def _clean_line(value: str, *, max_len: int = 400) -> str:
    return _CONTROL_RE.sub(" ", value or "").strip()[:max_len]


def _serialize_learning(rec: LearningMemoryRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "repository": rec.repo,
        "scope": rec.scope,
        "instruction": rec.instruction,
        "source_pr_number": rec.source_pr_number,
        "source_comment_id": rec.source_comment_id,
        "source_url": rec.source_url,
        "author": rec.author,
        "created_at": rec.created_at.astimezone(UTC).isoformat(),
        "active": rec.active,
    }


class CreateLearningRequest(BaseModel):
    """Add an explicit review instruction or suppression learning to a repository."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=4, max_length=500)
    scope: str = Field(default="repository", min_length=1, max_length=120)
    source_pr_number: int | None = Field(default=None, ge=1)
    source_url: str = Field(default="", max_length=400)
    active: bool = True

    @field_validator("instruction")
    @classmethod
    def _sanitize_instruction(cls, value: str) -> str:
        cleaned = redact_secrets_in_text(_clean_line(value, max_len=500))
        if len(cleaned) < 4:
            raise ValueError("instruction must be at least 4 characters")
        return cleaned

    @field_validator("scope")
    @classmethod
    def _sanitize_scope(cls, value: str) -> str:
        cleaned = _clean_line(value, max_len=120)
        if not cleaned:
            raise ValueError("scope cannot be empty")
        return cleaned

    @field_validator("source_url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not cleaned.startswith("https://"):
            raise ValueError("source_url must use https:// when provided")
        return cleaned


class UpdateLearningRequest(BaseModel):
    """Toggle `active` or refine `instruction` on an existing repository learning."""

    model_config = ConfigDict(extra="forbid")

    instruction: str | None = Field(default=None, min_length=4, max_length=500)
    active: bool | None = None

    @field_validator("instruction")
    @classmethod
    def _sanitize_instruction(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = redact_secrets_in_text(_clean_line(value, max_len=500))
        if len(cleaned) < 4:
            raise ValueError("instruction must be at least 4 characters")
        return cleaned


class RecordFeedbackSignalRequest(BaseModel):
    """Record a `+1` or `-1` feedback signal for adaptive confidence calibration."""

    model_config = ConfigDict(extra="forbid")

    pr_number: int = Field(default=1, ge=1, le=10_000_000)
    comment_id: int = Field(ge=1, le=10_000_000_000)
    polarity: Literal["+1", "-1"]
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    category: str = Field(default="bug", min_length=1, max_length=40)
    file: str = Field(default="src/app.py", min_length=1, max_length=300)
    line: int = Field(default=1, ge=0)
    title: str = Field(min_length=3, max_length=300)
    author_login: str | None = Field(default=None, max_length=80)

    @field_validator("file")
    @classmethod
    def _validate_file(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("file must be a safe repository-relative path")
        return norm


class GraphSymbolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=160)
    qualified_name: str = Field(min_length=1, max_length=220)
    kind: Literal["function", "method", "class"] = "function"
    path: str = Field(min_length=1, max_length=300)
    language: str = Field(default="python", min_length=1, max_length=40)
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=10, ge=1)
    signature: str = Field(min_length=1, max_length=400)
    calls: list[str] = Field(default_factory=list, max_length=80)
    error_contracts: list[str] = Field(default_factory=list, max_length=40)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("path must be a safe repository-relative path")
        return norm

    def to_symbol_node(self) -> SymbolNode:
        return SymbolNode(
            symbol_id=self.symbol_id,
            name=self.name,
            qualified_name=self.qualified_name,
            kind=self.kind,
            path=self.path,
            language=self.language.strip().lower(),
            start_line=self.start_line,
            end_line=max(self.start_line, self.end_line),
            signature=self.signature,
            calls=tuple(self.calls),
            error_contracts=tuple(self.error_contracts),
        )


class GraphImportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_path: str = Field(min_length=1, max_length=300)
    specifier: str = Field(min_length=1, max_length=240)
    imported_symbols: list[str] = Field(default_factory=list, max_length=80)
    resolved_path: str | None = Field(default=None, max_length=300)

    @field_validator("source_path")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("source_path must be a safe repository-relative path")
        return norm

    @field_validator("resolved_path")
    @classmethod
    def _validate_resolved(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("resolved_path must be a safe repository-relative path")
        return norm

    def to_import_edge(self) -> ImportEdge:
        return ImportEdge(
            source_path=self.source_path,
            specifier=self.specifier,
            imported_symbols=tuple(self.imported_symbols),
            resolved_path=self.resolved_path,
        )


class UpsertCodeGraphRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[GraphSymbolInput] = Field(default_factory=list, max_length=2_000)
    imports: list[GraphImportInput] = Field(default_factory=list, max_length=4_000)


def _default_code_graph() -> CodeGraph:
    symbols = (
        SymbolNode(
            symbol_id="src/api/auth.py::verify_csrf_token",
            name="verify_csrf_token",
            qualified_name="PlatformAuthStore.verify_csrf_token",
            kind="method",
            path="src/api/auth.py",
            language="python",
            start_line=210,
            end_line=228,
            signature="def verify_csrf_token(self, session_id: str, provided: str) -> bool",
            calls=("derive_csrf_token",),
            error_contracts=("PlatformAuthError",),
        ),
        SymbolNode(
            symbol_id="src/api/auth.py::derive_csrf_token",
            name="derive_csrf_token",
            qualified_name="derive_csrf_token",
            kind="function",
            path="src/api/auth.py",
            language="python",
            start_line=185,
            end_line=204,
            signature="def derive_csrf_token(session_id: str, secret: str) -> str",
            calls=(),
            error_contracts=("ValueError",),
        ),
        SymbolNode(
            symbol_id="src/api/v1/auth_routes.py::authenticate_request",
            name="authenticate_request",
            qualified_name="PlatformAuthRuntime.authenticate_request",
            kind="method",
            path="src/api/v1/auth_routes.py",
            language="python",
            start_line=92,
            end_line=148,
            signature="def authenticate_request(self, request: Request) -> AuthenticatedPrincipal",
            calls=("verify_csrf_token",),
            error_contracts=("HTTPException",),
        ),
        SymbolNode(
            symbol_id="src/api/server.py::create_app",
            name="create_app",
            qualified_name="create_app",
            kind="function",
            path="src/api/server.py",
            language="python",
            start_line=95,
            end_line=210,
            signature="def create_app(settings: Settings, **kwargs: Any) -> FastAPI",
            calls=("authenticate_request", "evaluate_quality_gate"),
            error_contracts=(),
        ),
        SymbolNode(
            symbol_id="src/security_engine/quality_gates.py::evaluate_quality_gate",
            name="evaluate_quality_gate",
            qualified_name="evaluate_quality_gate",
            kind="function",
            path="src/security_engine/quality_gates.py",
            language="python",
            start_line=1185,
            end_line=1315,
            signature="def evaluate_quality_gate(findings: Sequence[Finding], **kwargs) -> QualityGateEvaluation",
            calls=("map_finding_compliance",),
            error_contracts=("ValueError",),
        ),
        SymbolNode(
            symbol_id="web/src/lib/apiClient.ts::apiRequest",
            name="apiRequest",
            qualified_name="apiRequest",
            kind="function",
            path="web/src/lib/apiClient.ts",
            language="typescript",
            start_line=28,
            end_line=68,
            signature="export async function apiRequest<T>(path: string, init?: RequestInit): Promise<T>",
            calls=(),
            error_contracts=("ApiHttpError",),
        ),
    )
    imports = (
        ImportEdge(
            source_path="src/api/v1/auth_routes.py",
            specifier="api.auth",
            imported_symbols=("PlatformAuthStore", "verify_csrf_token"),
            resolved_path="src/api/auth.py",
        ),
        ImportEdge(
            source_path="src/api/server.py",
            specifier="api.v1.auth_routes",
            imported_symbols=("PlatformAuthRuntime", "authenticate_request"),
            resolved_path="src/api/v1/auth_routes.py",
        ),
        ImportEdge(
            source_path="src/api/v1/security_routes.py",
            specifier="security_engine.quality_gates",
            imported_symbols=("evaluate_quality_gate",),
            resolved_path="src/security_engine/quality_gates.py",
        ),
    )
    return CodeGraph(symbols=symbols, imports=imports)


class LearningsNotFoundError(LookupError):
    """Raised when a learning record does not exist in the target repository."""


class LearningsGraphStore:
    """Unified store combining `SQLitePullRequestMemory`, `AdaptiveFeedbackStore`, and `CodeGraph`."""

    def __init__(
        self,
        db_dir: Path | str,
        *,
        memory_store: SQLitePullRequestMemory | None = None,
        feedback_store: AdaptiveFeedbackStore | None = None,
    ) -> None:
        base = Path(db_dir)
        base.mkdir(parents=True, exist_ok=True)
        self._memory = memory_store or SQLitePullRequestMemory(base / "pr_memory.db")
        self._feedback = feedback_store or AdaptiveFeedbackStore(base / "reaction_feedback.db")
        self._graph_db_path = base / "graph_snapshots.db"
        self._init_graph_schema()

    def _connect_graph(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._graph_db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_graph_schema(self) -> None:
        with contextlib.closing(self._connect_graph()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS repo_code_graphs (
                    repo_key TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    graph_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)

    def list_learnings(
        self,
        repository: str,
        *,
        active_only: bool = False,
    ) -> dict[str, Any]:
        _, canonical = _normalize_repo(repository)
        records = self._memory.list_learnings(
            canonical,
            active_only=active_only,
            limit=100,
        )
        items = [_serialize_learning(r) for r in records]
        return {
            "repository": canonical,
            "total": len(items),
            "active_count": sum(1 for i in items if i["active"]),
            "learnings": items,
        }

    def create_learning(
        self,
        repository: str,
        payload: CreateLearningRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        _, canonical = _normalize_repo(repository)
        rec = self._memory.add_learning(
            repo=canonical,
            instruction=payload.instruction,
            scope=payload.scope,
            source_pr_number=payload.source_pr_number,
            source_url=payload.source_url,
            author=actor.strip() or "operator",
            active=payload.active,
        )
        return _serialize_learning(rec)

    def update_learning(
        self,
        repository: str,
        learning_id: int,
        payload: UpdateLearningRequest,
    ) -> dict[str, Any]:
        _, canonical = _normalize_repo(repository)
        with contextlib.closing(sqlite3.connect(self._memory.path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM learnings WHERE id = ? AND repo = ?",
                (learning_id, canonical),
            ).fetchone()
            if row is None:
                raise LearningsNotFoundError(f"Learning #{learning_id} not found for {canonical}.")
            next_instr = (
                payload.instruction if payload.instruction is not None else str(row["instruction"])
            )
            next_active = int(payload.active) if payload.active is not None else int(row["active"])
            conn.execute(
                "UPDATE learnings SET instruction = ?, active = ? WHERE id = ? AND repo = ?",
                (next_instr, next_active, learning_id, canonical),
            )
            conn.commit()

        records = self._memory.list_learnings(canonical, active_only=False, limit=100)
        updated = next((r for r in records if r.id == learning_id), None)
        if updated is None:
            raise LearningsNotFoundError(f"Learning #{learning_id} not found for {canonical}.")
        return _serialize_learning(updated)

    def delete_learning(self, repository: str, learning_id: int) -> None:
        _, canonical = _normalize_repo(repository)
        with contextlib.closing(sqlite3.connect(self._memory.path)) as conn:
            cur = conn.execute(
                "DELETE FROM learnings WHERE id = ? AND repo = ?",
                (learning_id, canonical),
            )
            conn.commit()
            if cur.rowcount == 0:
                raise LearningsNotFoundError(f"Learning #{learning_id} not found for {canonical}.")

    def get_feedback_summary(self, repository: str) -> dict[str, Any]:
        _, canonical = _normalize_repo(repository)
        stats = self._feedback.list_pattern_stats(canonical)
        category_multipliers = {
            cat: round(self._feedback.get_category_multiplier(canonical, cat), 4)
            for cat in FEEDBACK_CATEGORIES
        }
        return {
            "repository": canonical,
            "total_patterns": len(stats),
            "suppressed_count": sum(1 for s in stats if s.auto_suppressed),
            "protected_count": sum(1 for s in stats if s.protected_security),
            "category_multipliers": category_multipliers,
            "patterns": [s.as_dict() for s in stats],
        }

    def record_feedback_signal(
        self,
        repository: str,
        payload: RecordFeedbackSignalRequest,
        *,
        default_author: str,
    ) -> dict[str, Any]:
        _, canonical = _normalize_repo(repository)
        voter = (payload.author_login or default_author).strip()
        meta = OpenRabbitCommentMeta(
            kind="code_review",
            severity=payload.severity,
            category=payload.category.strip().lower(),
            file=payload.file,
            line=payload.line,
            title=payload.title,
        )
        outcome = self._feedback.record_reaction(
            repo=canonical,
            pr_number=payload.pr_number,
            comment_id=payload.comment_id,
            comment_meta=meta,
            author_login=voter,
            content=payload.polarity,
            memory=self._memory,
        )
        return {
            "recorded": bool(outcome.recorded_events),
            "pattern_stats": (outcome.pattern_stats.as_dict() if outcome.pattern_stats else None),
            "promoted_learning": (
                _serialize_learning(outcome.promoted_learning)
                if outcome.promoted_learning
                else None
            ),
        }

    def _load_code_graph(self, repository: str) -> tuple[str, CodeGraph, bool]:
        repo_key, canonical = _normalize_repo(repository)
        with contextlib.closing(self._connect_graph()) as conn:
            row = conn.execute(
                "SELECT repository, graph_json FROM repo_code_graphs WHERE repo_key = ?",
                (repo_key,),
            ).fetchone()
        if row is not None:
            raw = json.loads(str(row["graph_json"]))
            return str(row["repository"]), CodeGraph.from_dict(raw), False
        return canonical, _default_code_graph(), True

    def get_graph_overview(self, repository: str) -> dict[str, Any]:
        canonical, graph, is_default = self._load_code_graph(repository)
        languages = sorted({s.language for s in graph.symbols})
        return {
            "repository": canonical,
            "is_default": is_default,
            "total_symbols": len(graph.symbols),
            "total_imports": len(graph.imports),
            "languages": languages,
            "symbols": [s.to_dict() for s in graph.symbols],
            "imports": [i.to_dict() for i in graph.imports],
        }

    def save_code_graph(
        self,
        repository: str,
        payload: UpsertCodeGraphRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        graph = CodeGraph(
            symbols=[s.to_symbol_node() for s in payload.symbols],
            imports=[i.to_import_edge() for i in payload.imports],
        )
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect_graph()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO repo_code_graphs (
                        repo_key, repository, graph_json, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key) DO UPDATE SET
                        repository = excluded.repository,
                        graph_json = excluded.graph_json,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        repo_key,
                        canonical,
                        json.dumps(graph.to_dict()),
                        actor.strip() or "operator",
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return self.get_graph_overview(canonical)

    def query_symbol_ripple(
        self,
        repository: str,
        symbol_query: str,
        *,
        max_hops: int = 2,
    ) -> dict[str, Any]:
        canonical, graph, _ = self._load_code_graph(repository)
        clean_q = symbol_query.strip()
        if not clean_q:
            raise ValueError("symbol query cannot be empty")
        definitions = graph.find_definitions(clean_q)
        if not definitions:
            lowered = clean_q.lower()
            definitions = [
                s
                for s in graph.symbols
                if lowered in s.name.lower() or lowered in s.qualified_name.lower()
            ][:5]

        callers: list[dict[str, Any]] = []
        callees: list[dict[str, Any]] = []
        importers: list[dict[str, Any]] = []
        seen_callers: set[str] = set()
        seen_callees: set[str] = set()
        seen_importers: set[tuple[str, str]] = set()

        for defn in definitions:
            for edge in graph.callers_of(defn.name, target_path=defn.path, max_hops=max_hops):
                if edge.caller.symbol_id not in seen_callers:
                    seen_callers.add(edge.caller.symbol_id)
                    callers.append(
                        {
                            "hop": edge.hop,
                            "callee_name": edge.callee_name,
                            "caller": edge.caller.to_dict(),
                        }
                    )
            for target in graph.callees_of(defn, max_hops=max_hops):
                if target.symbol_id not in seen_callees:
                    seen_callees.add(target.symbol_id)
                    callees.append(target.to_dict())
            for imp in graph.importers_of(defn.path):
                imp_key = (imp.source_path, imp.specifier)
                if imp_key not in seen_importers:
                    seen_importers.add(imp_key)
                    importers.append(imp.to_dict())

        return {
            "repository": canonical,
            "query": clean_q,
            "max_hops": max_hops,
            "definitions": [d.to_dict() for d in definitions],
            "upstream_callers": callers,
            "downstream_callees": callees,
            "module_importers": importers,
        }


class LazyLearningsStoreHolder:
    """Defers SQLite initialization until an `/api/v1/learnings` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: LearningsGraphStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> LearningsGraphStore:
        if self._store is None:
            base = self._settings.resolved_platform_auth_db_path().parent
            self._store = LearningsGraphStore(base)
        return self._store


def build_learnings_router(
    runtime: PlatformAuthRuntime,
    holder: LazyLearningsStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/learnings` Learnings, Feedback & CodeGraph router."""
    router = APIRouter(prefix="/api/v1/learnings", tags=["learnings"])
    require_read = runtime.require_scope("reviews:read")
    require_write = runtime.require_scope("reviews:write")

    @router.get("/repositories/{owner}/{repo}")
    async def get_repo_learnings(
        owner: str,
        repo: str,
        request: Request,
        active_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return holder.store.list_learnings(canonical, active_only=active_only)

    @router.post(
        "/repositories/{owner}/{repo}",
        status_code=status.HTTP_201_CREATED,
    )
    async def post_repo_learning(
        owner: str,
        repo: str,
        payload: CreateLearningRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
            created = holder.store.create_learning(canonical, payload, actor=principal.user.login)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if event_bus is not None:
            event_bus.publish(
                "learnings.created",
                {"id": created["id"], "scope": created["scope"]},
                repository=canonical,
            )
        return {"learning": created}

    @router.patch("/repositories/{owner}/{repo}/items/{learning_id}")
    async def patch_repo_learning(
        owner: str,
        repo: str,
        learning_id: int,
        payload: UpdateLearningRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            updated = holder.store.update_learning(canonical, learning_id, payload)
        except LearningsNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if event_bus is not None:
            event_bus.publish(
                "learnings.updated",
                {"id": learning_id, "active": updated["active"]},
                repository=canonical,
            )
        return {"learning": updated}

    @router.delete("/repositories/{owner}/{repo}/items/{learning_id}")
    async def delete_repo_learning(
        owner: str,
        repo: str,
        learning_id: int,
        request: Request,
    ) -> dict[str, Any]:
        require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            holder.store.delete_learning(canonical, learning_id)
        except LearningsNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if event_bus is not None:
            event_bus.publish(
                "learnings.deleted",
                {"id": learning_id},
                repository=canonical,
            )
        return {"deleted": True, "id": learning_id}

    @router.get("/feedback/{owner}/{repo}")
    async def get_repo_feedback_triage(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return holder.store.get_feedback_summary(canonical)

    @router.post("/feedback/{owner}/{repo}")
    async def post_repo_feedback_signal(
        owner: str,
        repo: str,
        payload: RecordFeedbackSignalRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result = holder.store.record_feedback_signal(
            canonical,
            payload,
            default_author=principal.user.login,
        )
        if event_bus is not None:
            event_bus.publish(
                "learnings.feedback_recorded",
                {
                    "polarity": payload.polarity,
                    "promoted": result["promoted_learning"] is not None,
                },
                repository=canonical,
            )
        return result

    @router.get("/graph/{owner}/{repo}")
    async def get_repo_code_graph(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return holder.store.get_graph_overview(canonical)

    @router.put("/graph/{owner}/{repo}")
    async def put_repo_code_graph(
        owner: str,
        repo: str,
        payload: UpsertCodeGraphRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved = holder.store.save_code_graph(
            canonical,
            payload,
            actor=principal.user.login,
        )
        if event_bus is not None:
            event_bus.publish(
                "learnings.graph_updated",
                {
                    "total_symbols": saved["total_symbols"],
                    "total_imports": saved["total_imports"],
                },
                repository=canonical,
            )
        return saved

    @router.get("/graph/{owner}/{repo}/ripple")
    async def get_repo_symbol_ripple(
        owner: str,
        repo: str,
        request: Request,
        symbol: str = Query(min_length=1, max_length=200),
        max_hops: int = Query(default=2, ge=1, le=4),
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
            return holder.store.query_symbol_ripple(
                canonical,
                symbol,
                max_hops=max_hops,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
