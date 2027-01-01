"""OpenRabbit CLI entry point.

The Typer app is wired here. Concrete command bodies live under
``cli.commands`` so they remain unit-testable without going through the
CLI runner.
"""

from __future__ import annotations

import logging
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import cast

import typer
from rich.console import Console

from cli import exit_codes
from cli import logging as orlog
from cli.commands.agent_handoff import (
    AgentGateMode,
    AgentMinSeverity,
    build_agent_handoff_report,
    render_agent_handoff_json,
    render_agent_handoff_prompt,
    should_fail_agent_gate,
)
from cli.commands.ask import (
    render_answer,
    render_answer_json,
    render_answer_markdown,
    run_ask_blocking,
)
from cli.commands.changelog import (
    render_changelog_draft,
    render_changelog_draft_json,
    run_changelog_draft_blocking,
)
from cli.commands.connector_health import run_connector_health_check
from cli.commands.daemon import run_stop
from cli.commands.describe import (
    render_description,
    render_description_json,
    render_description_markdown,
    run_describe_blocking,
)
from cli.commands.docs import (
    render_docs_suggestions,
    render_docs_suggestions_json,
    run_docs_suggestions_blocking,
)
from cli.commands.eval import (
    parse_pr_numbers,
    parse_scenario_groups,
    render_eval_summary,
    run_eval_blocking,
)
from cli.commands.improve import (
    render_improvements,
    render_improvements_json,
    run_improve_blocking,
)
from cli.commands.index import run_index_blocking, run_qdrant_health_check_blocking
from cli.commands.init import InitConflict, run_init
from cli.commands.install_model import InstallResult, run_install_model
from cli.commands.labels import (
    render_label_proposals,
    render_label_proposals_json,
    run_label_proposals_blocking,
)
from cli.commands.memory import (
    MemoryOutputFormat,
    render_memory_export,
    render_memory_json,
    render_memory_learnings,
    render_memory_prune,
    render_memory_summary,
    run_memory_export,
    run_memory_inspect,
    run_memory_learnings,
    run_memory_prune,
)
from cli.commands.model_health import run_model_health_check_blocking
from cli.commands.output import OutputFormat, TextJsonOutputFormat
from cli.commands.review import (
    ReviewMode,
    render_review_json,
    render_summary,
    run_local_review_blocking,
    run_review_blocking,
)
from cli.commands.server import ServerError, run_server
from cli.commands.similar_issues import (
    render_similar_issues,
    render_similar_issues_json,
    run_similar_issues_blocking,
)
from cli.commands.start import StartError, run_start_blocking
from configs import ConfigNotFoundError, Settings, load_settings
from github_ import GitHubAPIError, GitHubAuthError, LocalDiffError, LocalDiffMode
from mcp_server import run_mcp_stdio_blocking

try:
    __version__ = version("openrabbit")
except PackageNotFoundError:  # pragma: no cover - editable install fallback
    __version__ = "0.0.0+local"

app = typer.Typer(
    name="openrabbit",
    help="Open-source, self-hosted AI Pull Request Review platform.",
    no_args_is_help=True,
    add_completion=False,
)

_console = Console()
_err = Console(stderr=True)


def _version_callback(value: bool) -> None:
    if value:
        _console.print(f"openrabbit {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Only show warnings and errors."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show debug-level logs."),
) -> None:
    """OpenRabbit CLI root."""
    if quiet and verbose:
        _err.print("[red]--quiet and --verbose are mutually exclusive.[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    orlog.configure(level=level)


@app.command()
def init(
    path: Path = typer.Option(
        Path("."),
        "--path",
        "-p",
        exists=False,
        file_okay=False,
        dir_okay=True,
        help="Target repository directory.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite existing files in .openrabbit/.",
    ),
) -> None:
    """Create the ``.openrabbit/`` configuration scaffold."""
    target = path.resolve()
    try:
        result = run_init(target, force=force)
    except InitConflict as exc:
        _err.print(
            "[red]Refusing to overwrite existing files. "
            "Re-run with --force to replace them:[/red]"
        )
        for conflict in exc.conflicts:
            _err.print(f"  - {conflict}")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except FileNotFoundError:
        _err.print(f"[red]Target directory does not exist: {target}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except NotADirectoryError:
        _err.print(f"[red]Target path is not a directory: {target}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None

    _console.print(f"[green]Initialized OpenRabbit in {result.scaffold_dir}[/green]")
    for path_ in result.created:
        _console.print(f"  [green]+[/green] {path_.relative_to(target)}")
    for path_ in result.overwritten:
        _console.print(f"  [yellow]~[/yellow] {path_.relative_to(target)} (overwritten)")


def _not_implemented(command: str, phase: str) -> None:
    _err.print(f"[yellow]{command}: not implemented yet ({phase}).[/yellow]")
    raise typer.Exit(code=exit_codes.NOT_IMPLEMENTED)


def _load_settings_or_exit(workspace: Path) -> object:
    """Load settings rooted at ``workspace`` or exit with a clear message."""
    try:
        return load_settings(workspace)
    except ConfigNotFoundError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None


@app.command()
def start(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to watch, in owner/repo form. Overrides repository.target.",
    ),
    once: bool = typer.Option(
        False,
        "--once",
        help="Run one polling cycle and exit.",
    ),
) -> None:
    """Run the polling service in the foreground."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        run_start_blocking(settings, workspace=workspace, repo=repo, once=once)  # type: ignore[arg-type]
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except GitHubAuthError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None


@app.command()
def server(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Interface to bind. Use 0.0.0.0 only for intentional network exposure.",
    ),
    port: int = typer.Option(
        8000,
        "--port",
        min=1,
        max=65_535,
        help="TCP port for the webhook and Web Platform server.",
    ),
    ui: bool = typer.Option(
        False,
        "--ui",
        help="Serve the bundled OpenRabbit Web Platform SPA and /api/v1 routes on one port.",
    ),
    ui_dist: Path | None = typer.Option(
        None,
        "--ui-dist",
        help="Optional path to a compiled Web Platform dist/ directory.",
    ),
) -> None:
    """Run the optional GitHub webhook and Web Platform server in the foreground."""
    settings = cast(Settings, _load_settings_or_exit(workspace.resolve()))
    try:
        if ui or ui_dist is not None:
            run_server(
                settings,
                host=host,
                port=port,
                serve_ui=True,
                ui_dist=ui_dist,
            )
        else:
            run_server(settings, host=host, port=port)
    except ServerError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None


@app.command("mcp-server")
def mcp_server(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repository or workspace served by the local stdio MCP server.",
    ),
) -> None:
    """Run OpenRabbit's inbound Model Context Protocol (MCP) server over stdio."""
    orlog.configure(level=logging.WARNING)
    resolved_workspace = workspace.resolve()
    settings = _load_settings_or_default_local(resolved_workspace)
    run_mcp_stdio_blocking(settings)


@app.command()
def stop(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
) -> None:
    """Stop the running OpenRabbit daemon."""
    result = run_stop(workspace.resolve())
    if result.status == "failed":
        _err.print(f"[red]{result.message}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    color = "green" if result.status == "stopped" else "yellow"
    _console.print(f"[{color}]{result.message}[/{color}]")


@app.command()
def index(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    qdrant_host: str = typer.Option(
        "localhost",
        "--qdrant-host",
        help="Qdrant server host.",
    ),
    qdrant_port: int = typer.Option(
        6333,
        "--qdrant-port",
        help="Qdrant server port.",
    ),
    health: bool = typer.Option(
        False,
        "--health",
        help="Check Qdrant connectivity and list collections without indexing.",
    ),
) -> None:
    """Scan the current repository and rebuild the RAG index."""
    workspace = workspace.resolve()
    if health:
        health_result = run_qdrant_health_check_blocking(
            qdrant_host=qdrant_host,
            qdrant_port=qdrant_port,
        )
        if health_result.ok:
            collections = (
                ", ".join(health_result.collections) if health_result.collections else "none"
            )
            _console.print(f"[green]{health_result.message}[/green]")
            _console.print(f"  Collections: {collections}")
            return
        _err.print(f"[red]{health_result.message}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    try:
        index_result = run_index_blocking(
            workspace, qdrant_host=qdrant_host, qdrant_port=qdrant_port
        )
    except Exception as exc:
        _err.print(f"[red]Indexing failed: {exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    _console.print(
        f"[green]Indexed {index_result.chunks_indexed} chunks from "
        f"{index_result.files_scanned} files.[/green]"
    )


@app.command("model-health")
def model_health(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
) -> None:
    """Check the configured model provider without running a PR review."""
    settings = _load_settings_or_exit(workspace.resolve())
    result = run_model_health_check_blocking(settings)  # type: ignore[arg-type]
    detail = f"{result.provider} / {result.model}: {result.message}"
    if result.ok:
        _console.print(f"[green]{detail}[/green]")
        return
    _err.print(f"[red]{detail}[/red]")
    raise typer.Exit(code=exit_codes.USER_ERROR)


@app.command("connector-health")
def connector_health(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
) -> None:
    """List optional connector configuration and read-only health state."""
    settings = _load_settings_or_exit(workspace.resolve())
    results = run_connector_health_check(settings)  # type: ignore[arg-type]
    has_unavailable_enabled = False
    for result in results:
        if result.enabled and not result.available:
            has_unavailable_enabled = True
        color = "green" if result.available else ("red" if result.enabled else "yellow")
        state = (
            "available" if result.available else ("unavailable" if result.enabled else "disabled")
        )
        _console.print(
            f"[{color}]{result.name}[/{color}] "
            f"({result.source_kind}): {state} - {result.reason}"
        )
    if has_unavailable_enabled:
        raise typer.Exit(code=exit_codes.USER_ERROR)


def _load_settings_or_default_local(workspace: Path) -> Settings:
    """Load workspace settings or synthesize zero-config local defaults."""
    try:
        return load_settings(workspace)
    except ConfigNotFoundError:
        fallback = Settings()
        fallback._workspace_root = workspace
        fallback.memory.enabled = False
        return fallback


@app.command()
def review(
    pr: int | None = typer.Option(None, "--pr", help="Pull request number to review."),
    local: bool = typer.Option(
        False,
        "--local",
        help="Review uncommitted working-tree and staged changes locally before opening a PR.",
    ),
    staged: bool = typer.Option(
        False,
        "--staged",
        help="Review staged Git index changes locally before committing.",
    ),
    branch: str | None = typer.Option(
        None,
        "--branch",
        help="Review committed changes on the current branch against a base ref (for example main).",
    ),
    include_untracked: bool = typer.Option(
        True,
        "--include-untracked/--no-include-untracked",
        help="Include untracked non-ignored files when running --local.",
    ),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/ or the local Git worktree.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to review, in owner/repo form. Overrides repository.target.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the review summary without posting comments to GitHub.",
    ),
    mode: ReviewMode = typer.Option(
        ReviewMode.INCREMENTAL,
        "--mode",
        case_sensitive=False,
        help="Review publish mode: incremental posts only new findings; full reposts all findings.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
    agent: bool = typer.Option(
        False,
        "--agent",
        "--prompt-only",
        help="Emit a token-efficient coding-agent repair brief (or structured handoff JSON with --format json) for automated generate-review-fix loops.",
    ),
    fail_on: AgentGateMode = typer.Option(
        AgentGateMode.NONE,
        "--fail-on",
        case_sensitive=False,
        help="Exit with code 4 when blocking issues exist: none, quality-gate, or findings.",
    ),
    min_severity: AgentMinSeverity | None = typer.Option(
        None,
        "--min-severity",
        case_sensitive=False,
        help="Minimum finding severity to include in --agent handoff tasks (low, medium, high, critical).",
    ),
) -> None:
    """Run a pull request review (--pr N) or local pre-PR review (--local, --staged, --branch)."""
    target_count = int(pr is not None) + int(local) + int(staged) + int(branch is not None)
    if target_count == 0:
        _err.print(
            "[red]Specify a review target: --pr <number>, --local, --staged, or --branch <base>.[/red]"
        )
        raise typer.Exit(code=exit_codes.USER_ERROR)
    if target_count > 1:
        _err.print(
            "[red]Choose only one review target among --pr, --local, --staged, and --branch.[/red]"
        )
        raise typer.Exit(code=exit_codes.USER_ERROR)

    workspace = workspace.resolve()
    if pr is not None:
        settings = cast(Settings, _load_settings_or_exit(workspace))
        effective_dry_run = True if agent else dry_run
        try:
            summary = run_review_blocking(
                settings,
                number=pr,
                repo=repo,
                dry_run=effective_dry_run,
                mode=mode,
            )
        except ValueError as exc:
            _err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=exit_codes.USER_ERROR) from None
        except StartError as exc:
            _err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=exit_codes.USER_ERROR) from None
        except (GitHubAuthError, GitHubAPIError) as exc:
            _err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=exit_codes.USER_ERROR) from None
    else:
        settings = _load_settings_or_default_local(workspace)
        local_mode = (
            LocalDiffMode.LOCAL
            if local
            else (LocalDiffMode.STAGED if staged else LocalDiffMode.BRANCH)
        )
        try:
            summary = run_local_review_blocking(
                settings,
                local_mode=local_mode,
                base_ref=branch,
                repo=repo,
                workspace=workspace,
                include_untracked=include_untracked,
            )
        except (ValueError, LocalDiffError) as exc:
            _err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=exit_codes.USER_ERROR) from None

    handoff_report = (
        build_agent_handoff_report(
            summary,
            min_severity=min_severity,
            fail_on=fail_on,
        )
        if (agent or fail_on is not AgentGateMode.NONE)
        else None
    )

    if agent and handoff_report is not None:
        if output_format is TextJsonOutputFormat.JSON:
            render_agent_handoff_json(handoff_report, sys.stdout)
        else:
            render_agent_handoff_prompt(handoff_report, sys.stdout)
    elif output_format is TextJsonOutputFormat.JSON:
        render_review_json(summary, sys.stdout)
    else:
        render_summary(summary, sys.stdout)

    if handoff_report is not None and should_fail_agent_gate(handoff_report, fail_on=fail_on):
        raise typer.Exit(code=exit_codes.FINDINGS_DETECTED)


@app.command()
def describe(
    pr: int = typer.Option(..., "--pr", help="Pull request number to describe."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to describe, in owner/repo form. Overrides repository.target.",
    ),
    output_format: OutputFormat = typer.Option(
        OutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text, markdown, or json.",
    ),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="Create or update OpenRabbit's managed PR summary comment.",
    ),
) -> None:
    """Generate a read-only summary and walkthrough of a pull request."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_describe_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            repo=repo,
            publish=publish,
        )
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is OutputFormat.JSON:
        render_description_json(summary, sys.stdout)
    elif output_format is OutputFormat.MARKDOWN:
        render_description_markdown(summary, sys.stdout)
    else:
        render_description(summary, sys.stdout)


@app.command()
def ask(
    question: str = typer.Argument(..., help="Question to ask about the pull request."),
    pr: int = typer.Option(..., "--pr", help="Pull request number to ask about."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to ask about, in owner/repo form. Overrides repository.target.",
    ),
    focus_file: str | None = typer.Option(
        None,
        "--file",
        help="Changed file to focus the question on. Must be used with --line.",
    ),
    focus_line: int | None = typer.Option(
        None,
        "--line",
        help="Changed new-side line to focus the question on. Must be used with --file.",
    ),
    output_format: OutputFormat = typer.Option(
        OutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text, markdown, or json.",
    ),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="Create or update OpenRabbit's managed PR answer comment.",
    ),
) -> None:
    """Ask an evidence-based question about a pull request."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_ask_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            question=question,
            repo=repo,
            publish=publish,
            focus_file=focus_file,
            focus_line=focus_line,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is OutputFormat.JSON:
        render_answer_json(summary, sys.stdout)
    elif output_format is OutputFormat.MARKDOWN:
        render_answer_markdown(summary, sys.stdout)
    else:
        render_answer(summary, sys.stdout)


@app.command()
def improve(
    pr: int = typer.Option(..., "--pr", help="Pull request number to improve."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to improve, in owner/repo form. Overrides repository.target.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print improvement suggestions without posting them to GitHub.",
    ),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="Publish grounded, actionable improvement suggestions to GitHub.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
) -> None:
    """Generate improvement suggestions for changed pull request lines."""
    if dry_run and publish:
        _err.print("[red]--dry-run and --publish are mutually exclusive.[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_improve_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            repo=repo,
            dry_run=dry_run,
            publish=publish,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is TextJsonOutputFormat.JSON:
        render_improvements_json(summary, sys.stdout)
    else:
        render_improvements(summary, sys.stdout)


@app.command("labels")
def labels_command(
    pr: int = typer.Option(..., "--pr", help="Pull request number to label."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to inspect, in owner/repo form. Overrides repository.target.",
    ),
    limit: int = typer.Option(
        8,
        "--limit",
        min=1,
        help="Maximum number of label proposals to print.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Apply proposed labels that already exist in the repository.",
    ),
) -> None:
    """Suggest pull request labels and optionally apply existing proposals."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_label_proposals_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            repo=repo,
            limit=limit,
            apply=apply,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is TextJsonOutputFormat.JSON:
        render_label_proposals_json(summary, sys.stdout)
    else:
        render_label_proposals(summary, sys.stdout)


@app.command("changelog")
def changelog_command(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to inspect, in owner/repo form. Overrides repository.target.",
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Only include PRs merged on or after this date or ISO datetime.",
    ),
    until: str | None = typer.Option(
        None,
        "--until",
        help="Only include PRs merged on or before this date or ISO datetime.",
    ),
    limit: int = typer.Option(
        30,
        "--limit",
        min=1,
        help="Maximum number of merged PRs to include in the draft.",
    ),
    scan_limit: int = typer.Option(
        100,
        "--scan-limit",
        min=1,
        help="Maximum number of closed PRs to scan from GitHub.",
    ),
    notes: list[Path] | None = typer.Option(
        None,
        "--notes",
        help="Optional local release notes file to include as bounded context. Repeatable.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
) -> None:
    """Draft release changelog notes from merged pull requests."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_changelog_draft_blocking(
            settings,  # type: ignore[arg-type]
            repo=repo,
            workspace=workspace,
            since=since,
            until=until,
            limit=limit,
            scan_limit=scan_limit,
            notes=notes,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is TextJsonOutputFormat.JSON:
        render_changelog_draft_json(summary, sys.stdout)
    else:
        render_changelog_draft(summary, sys.stdout)


@app.command("docs")
def docs_command(
    pr: int = typer.Option(..., "--pr", help="Pull request number to inspect."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to inspect, in owner/repo form. Overrides repository.target.",
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        min=1,
        help="Maximum number of documentation suggestions to print.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
) -> None:
    """Suggest documentation updates for a pull request."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_docs_suggestions_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            repo=repo,
            limit=limit,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is TextJsonOutputFormat.JSON:
        render_docs_suggestions_json(summary, sys.stdout)
    else:
        render_docs_suggestions(summary, sys.stdout)


@app.command("similar-issues")
def similar_issues_command(
    pr: int = typer.Option(..., "--pr", help="Pull request number to inspect."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to inspect, in owner/repo form. Overrides repository.target.",
    ),
    limit: int = typer.Option(
        8,
        "--limit",
        min=1,
        help="Maximum number of similar issues to print.",
    ),
    search_limit: int = typer.Option(
        20,
        "--search-limit",
        min=1,
        help="Maximum number of GitHub issue search results to inspect.",
    ),
    output_format: TextJsonOutputFormat = typer.Option(
        TextJsonOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format: text or json.",
    ),
) -> None:
    """Find similar GitHub issues for a pull request without writing to GitHub."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        summary = run_similar_issues_blocking(
            settings,  # type: ignore[arg-type]
            number=pr,
            repo=repo,
            limit=limit,
            search_limit=search_limit,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    if output_format is TextJsonOutputFormat.JSON:
        render_similar_issues_json(summary, sys.stdout)
    else:
        render_similar_issues(summary, sys.stdout)


@app.command("eval")
def eval_command(
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to evaluate, in owner/repo form. Overrides repository.target.",
    ),
    prs: str = typer.Option(
        "1,2,3,4,5",
        "--prs",
        help="Comma or space separated PR numbers to evaluate.",
    ),
    output: Path = typer.Option(
        Path(".openrabbit/reports/review-eval.json"),
        "--output",
        "-o",
        help="JSON report path.",
    ),
    markdown: Path | None = typer.Option(
        Path(".openrabbit/reports/review-eval.md"),
        "--markdown",
        help="Markdown dashboard path. Use an explicit path to override the default.",
    ),
    compare: Path | None = typer.Option(
        None,
        "--compare",
        help="Previous eval JSON report to compare against.",
    ),
    expectations: Path | None = typer.Option(
        None,
        "--expectations",
        help="JSON file with expected finding assertions.",
    ),
    scenario_group: list[str] | None = typer.Option(
        None,
        "--scenario-group",
        help="Named scenario group in NAME=1,2 format. Repeat for multiple groups.",
    ),
) -> None:
    """Run a local evaluation over selected pull requests and write a test log."""
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        pr_numbers = parse_pr_numbers(prs)
        groups = parse_scenario_groups(scenario_group, pr_numbers)
        report = run_eval_blocking(
            settings,  # type: ignore[arg-type]
            repo=repo,
            prs=pr_numbers,
            output=output,
            markdown=markdown,
            compare=compare,
            expectations=expectations,
            scenario_groups=groups,
        )
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except (GitHubAuthError, GitHubAPIError) as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    import sys

    render_eval_summary(report, sys.stdout)


@app.command("memory")
def memory(
    pr: int | None = typer.Option(None, "--pr", help="Pull request number to inspect."),
    workspace: Path = typer.Option(
        Path("."),
        "--workspace",
        "-w",
        help="Path to the repo that contains .openrabbit/.",
    ),
    repo: str | None = typer.Option(
        None,
        "--repo",
        "-r",
        help="Repository to inspect, in owner/repo form. Overrides repository.target.",
    ),
    output_format: MemoryOutputFormat = typer.Option(
        MemoryOutputFormat.TEXT,
        "--format",
        case_sensitive=False,
        help="Output format for inspect/prune/export summaries: text or json.",
    ),
    export: Path | None = typer.Option(
        None,
        "--export",
        help="Write repository memory to this JSON path.",
    ),
    prune_before: str | None = typer.Option(
        None,
        "--prune-before",
        help="Delete local memory older than this ISO date, for example 2026-01-01.",
    ),
    learnings: bool = typer.Option(
        False,
        "--learnings",
        help="Inspect active repository learnings instead of one PR.",
    ),
) -> None:
    """Inspect local OpenRabbit memory for a pull request."""
    if export is not None and prune_before is not None:
        _err.print("[red]--export and --prune-before must be run separately.[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    if learnings and (export is not None or prune_before is not None or pr is not None):
        _err.print(
            "[red]--learnings must be run separately from --pr, --export, and --prune-before.[/red]"
        )
        raise typer.Exit(code=exit_codes.USER_ERROR)
    if export is None and prune_before is None and not learnings and pr is None:
        _err.print("[red]--pr is required unless --export or --prune-before is used.[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR)
    workspace = workspace.resolve()
    settings = _load_settings_or_exit(workspace)
    try:
        if export is not None:
            summary = run_memory_export(settings, repo=repo, output=export)  # type: ignore[arg-type]
            if output_format is MemoryOutputFormat.JSON:
                render_memory_json(summary, sys.stdout)
            else:
                render_memory_export(summary, sys.stdout)
            return
        if prune_before is not None:
            summary = run_memory_prune(
                settings,  # type: ignore[arg-type]
                repo=repo,
                prune_before=prune_before,
            )
            if output_format is MemoryOutputFormat.JSON:
                render_memory_json(summary, sys.stdout)
            else:
                render_memory_prune(summary, sys.stdout)
            return
        if learnings:
            summary = run_memory_learnings(settings, repo=repo)  # type: ignore[arg-type]
            if output_format is MemoryOutputFormat.JSON:
                render_memory_json(summary, sys.stdout)
            else:
                render_memory_learnings(summary, sys.stdout)
            return
        summary = run_memory_inspect(settings, repo=repo, pr_number=pr or 0)  # type: ignore[arg-type]
    except ValueError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    except StartError as exc:
        _err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None
    if output_format is MemoryOutputFormat.JSON:
        render_memory_json(summary, sys.stdout)
    else:
        render_memory_summary(summary, sys.stdout)


@app.command("install-model")
def install_model(
    model_id: str = typer.Option(
        "openrabbit/openrabbit-reviewer-v1",
        "--model-id",
        "-m",
        help="HuggingFace Hub repo ID to install.",
    ),
    install_dir: Path | None = typer.Option(
        None,
        "--install-dir",
        help="Directory to install the adapter into. Defaults to ~/.openrabbit/models/.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        "-t",
        help="HuggingFace Hub token for private repos.",
        envvar="HF_TOKEN",
    ),
) -> None:
    """Download and install the OpenRabbit-Reviewer-v1 LoRA adapter."""
    try:
        result: InstallResult = run_install_model(
            model_id=model_id,
            install_dir=install_dir,
            token=token,
        )
    except (FileNotFoundError, RuntimeError, ImportError) as exc:
        _err.print(f"[red]install-model failed: {exc}[/red]")
        raise typer.Exit(code=exit_codes.USER_ERROR) from None

    _console.print(f"[green]Installed {result.model_id}[/green]")
    _console.print(f"  Adapter path: {result.install_dir}")


if __name__ == "__main__":  # pragma: no cover
    app()
