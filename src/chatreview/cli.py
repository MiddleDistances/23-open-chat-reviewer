from __future__ import annotations

import importlib.util
import json
import os
import platform
import secrets
import shlex
import subprocess
import sys
import textwrap
import webbrowser
from contextlib import suppress
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import typer

from chatreview.api import create_app
from chatreview.automation import automation_status
from chatreview.central_network import CentralNetworkError, prepare_central_network
from chatreview.config import Settings, default_settings
from chatreview.db import (
    close_pools,
    database,
    migrate,
    rebuild_lexical_indexes,
    rebuild_search_indexes,
    suspend_search_indexes,
)
from chatreview.db import doctor as database_doctor
from chatreview.episodes import EpisodeBuilder, write_episode_summary
from chatreview.exporter import collect_evidence, write_export
from chatreview.ingest import sync_sources
from chatreview.inventory import build_inventory, write_inventory
from chatreview.network import tailscale_identity
from chatreview.providers import ClaudeAdapter, CodexAdapter, GeminiAdapter, GitAdapter, OpenCodeAdapter
from chatreview.providers.claude import claude_root_has_input
from chatreview.reporting import build_baseline_report, write_baseline_report
from chatreview.resume import (
    ProviderResumeModel,
    ResumeError,
    ResumeSurfaceRefresher,
    list_resume_surfaces,
)
from chatreview.review import available_labels, build_review_queue, save_review
from chatreview.search import SearchFilters, lexical_search, reciprocal_rank_fusion
from chatreview.semantic import (
    DEFAULT_MODEL as DEFAULT_EMBEDDING_MODEL,
)
from chatreview.semantic import (
    DEFAULT_MODEL_REVISION,
    DeriveOptions,
    SemanticDeriver,
    SemanticPolicy,
    SemanticSearchService,
    list_semantic_runs,
)
from chatreview.source_selection import HistoryScope
from chatreview.storage import app as storage_app
from chatreview.summary_jobs import SummaryAgentId, save_summary_agent, selected_provider_kind
from chatreview.summary_providers import SummaryProviderError, provider_from_environment
from chatreview.summary_setup import (
    SummaryConfigurationError,
    SummaryProbeResult,
    current_configuration,
    probe_openai_compatible,
    save_runtime_configuration,
)
from chatreview.timesheets import (
    TimesheetFilters,
    build_timesheet,
    export_timesheet,
    financial_year_dates,
)
from chatreview.token_costs import build_token_costs, import_price_book, token_cost_report
from chatreview.token_usage import backfill_usage
from chatreview.worker import run_cycle, run_forever
from chatreview.writer_setup import WriterInstallError, WriterInstallPlan, install_writer

app = typer.Typer(
    name="open-chat-reviewer",
    help="Archive, search, summarize, and review local AI chats and Git activity.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
token_costs_app = typer.Typer(help="Import pricing and build optional API-equivalent cost snapshots.")
app.add_typer(token_costs_app, name="token-costs")
db_app = typer.Typer(help="Inspect and migrate PostgreSQL.")
resume_app = typer.Typer(help="Build and inspect evidence-bounded resume cards.")
semantic_app = typer.Typer(help="Build and inspect optional semantic indexes.")
timesheets_app = typer.Typer(help="Build and export overlap-aware workload intervals.")
worker_app = typer.Typer(help="Run repeatable sync and derivation cycles.")
writer_app = typer.Typer(help="Install and operate source-only writer machines.")
network_app = typer.Typer(help="Prepare private central-node connectivity.")
summary_app = typer.Typer(help="Configure the machine-local summary provider.")
sources_app = typer.Typer(help="Inspect machine-local conversation and Git source folders.")
app.add_typer(db_app, name="db")
app.add_typer(storage_app, name="storage")
app.add_typer(resume_app, name="resume")
app.add_typer(semantic_app, name="semantic")
app.add_typer(timesheets_app, name="timesheets")
app.add_typer(worker_app, name="worker")
app.add_typer(writer_app, name="writer")
app.add_typer(network_app, name="network")
app.add_typer(summary_app, name="summary")
app.add_typer(sources_app, name="sources")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", help="Runtime state directory (default: ./.chatreview)."),
]
CodexRoot = Annotated[
    list[Path] | None,
    typer.Option("--codex-root", help="Codex home/history root; repeat for another location."),
]
ClaudeRoot = Annotated[
    list[Path] | None,
    typer.Option("--claude-root", help="Claude home/history root; repeat for another location."),
]
OpenCodeRoot = Annotated[
    list[Path] | None,
    typer.Option(
        "--opencode-root", help="OpenCode data folder containing opencode.db; repeat for another location."
    ),
]
GeminiRoot = Annotated[
    list[Path] | None,
    typer.Option("--gemini-root", help="Gemini CLI home/history root; repeat for another location."),
]
GitRoot = Annotated[
    list[Path] | None,
    typer.Option(
        "--git-root",
        help="Root containing recursively discovered Git repositories; repeat for another location.",
    ),
]


@app.callback()
def _close_database_pools(context: typer.Context) -> None:
    """Release PostgreSQL pools deterministically after each command."""

    context.call_on_close(close_pools)


def _settings(
    data_dir: Path | None,
    codex_root: list[Path] | None,
    claude_root: list[Path] | None,
    gemini_root: list[Path] | None = None,
    git_root: list[Path] | None = None,
    opencode_root: list[Path] | None = None,
) -> Settings:
    return default_settings(
        data_dir=data_dir,
        codex_root=codex_root,
        claude_root=claude_root,
        gemini_root=gemini_root,
        git_root=git_root,
        opencode_root=opencode_root,
    )


def _adapters(settings: Settings, *, include_git: bool) -> list:
    adapters = [
        CodexAdapter(settings.roots_for("codex")),
        ClaudeAdapter(settings.roots_for("claude")),
        GeminiAdapter(settings.roots_for("gemini")),
        OpenCodeAdapter(settings.roots_for("opencode"), settings.data_dir / "opencode-sources"),
    ]
    if include_git:
        adapters.append(GitAdapter(settings.roots_for("git"), settings.git_sources_dir))
    return adapters


def _provider_selection(provider: list[str] | None, *, include_git: bool) -> set[str] | None:
    allowed = {"codex", "claude", "gemini", "opencode", "git"}
    selected = set(provider or ())
    invalid = selected - allowed
    if invalid:
        raise typer.BadParameter(
            f"unknown provider(s): {', '.join(sorted(invalid))}; use codex, claude, gemini, opencode, or git"
        )
    if selected:
        if not include_git:
            selected.discard("git")
        return selected
    return None if include_git else {"codex", "claude", "gemini", "opencode"}


def _source_root_has_input(provider: str, root: Path) -> bool:
    if provider == "codex":
        return (
            (root / "sessions").is_dir()
            or (root / "archived_sessions").is_dir()
            or (root / "history.jsonl").is_file()
        )
    if provider == "claude":
        return claude_root_has_input(root)
    if provider == "opencode":
        return (root / "opencode.db").is_file()
    if provider == "gemini":
        return (root / "tmp").is_dir() or (root / "antigravity" / "brain").is_dir()
    return root.is_dir()


@sources_app.command("check")
def sources_check(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
) -> None:
    """Verify that at least one configured machine-local source folder exists."""

    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    found = False
    configured = 0
    for provider in ("codex", "claude", "gemini", "opencode", "git"):
        for root in settings.roots_for(provider):
            configured += 1
            present = _source_root_has_input(provider, root)
            found = found or present
            typer.echo(f"[{'OK' if present else 'INFO':4}] {provider}: {root}")
    if not found:
        detail = "no folders are configured" if configured == 0 else "configured folders contain no sources"
        typer.echo(f"No Codex, Claude, Gemini, OpenCode, or Git sources found: {detail}.", err=True)
        raise typer.Exit(1)


def _tailscale_identity() -> tuple[str, str] | None:
    """Return the active Tailscale IPv4 and preferred MagicDNS name, if available."""

    identity = tailscale_identity()
    return (identity.ipv4, identity.dns_name) if identity else None


def _summary_data_dir(data_dir: Path | None, *, create: bool = True) -> Path:
    """Resolve the local summary setup directory without loading database settings."""

    configured = os.environ.get("CHATREVIEW_DATA_DIR", "").strip()
    resolved = (data_dir or (Path(configured) if configured else Path(".chatreview"))).expanduser()
    if create:
        resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
        with suppress(OSError):
            resolved.chmod(0o700)
    return resolved


def _print_summary_probe(result: SummaryProbeResult) -> None:
    """Print staged, credential-free probe feedback for a terminal user or agent."""

    for check in result.checks:
        marker = "OK" if check.get("status") == "passed" else "FAIL"
        typer.echo(f"[{marker:4}] {check.get('message', 'Summary endpoint check')}")
    if result.models:
        typer.echo("Models: " + ", ".join(result.models))
    typer.echo(result.message)


@summary_app.command("configure")
def summary_configure(
    base_url: Annotated[
        str,
        typer.Option("--base-url", help="OpenAI-compatible model server URL, including /v1."),
    ],
    model: Annotated[
        str | None,
        typer.Option("--model", help="Model id; omitted only when the endpoint advertises one model."),
    ] = None,
    disable_thinking: Annotated[
        bool,
        typer.Option(
            "--disable-thinking/--allow-thinking",
            help="Ask compatible Qwen servers not to return reasoning traces.",
        ),
    ] = False,
    data_dir: DataDir = None,
) -> None:
    """Probe and save one credential-free OpenAI-compatible summary configuration."""

    runtime_dir = _summary_data_dir(data_dir)
    try:
        result = probe_openai_compatible(
            base_url,
            model=model,
            api_key=os.environ.get("CHATREVIEW_SUMMARY_API_KEY") or None,
        )
    except SummaryConfigurationError as exc:
        typer.echo(f"Summary configuration stopped: {exc}", err=True)
        raise typer.Exit(2) from exc
    _print_summary_probe(result)
    if not result.ok:
        raise typer.Exit(1)
    selected_model = result.selected_model
    if selected_model is None:
        if len(result.models) != 1:
            typer.echo(
                "More than one model is available; run configure again with --model MODEL.",
                err=True,
            )
            raise typer.Exit(2)
        selected_model = result.models[0]
    try:
        configuration = save_runtime_configuration(
            runtime_dir,
            provider="openai-compatible",
            model=selected_model,
            base_url=result.base_url or base_url,
            disable_thinking=disable_thinking,
        )
    except SummaryConfigurationError as exc:
        typer.echo(f"Summary configuration could not be saved: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"Saved summary provider for model {configuration.model}.")
    typer.echo(f"Runtime file: {runtime_dir / 'summary-provider.json'} (mode 600)")


@summary_app.command("probe")
def summary_probe(
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Endpoint to test; defaults to saved/environment settings."),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Optional model id to verify."),
    ] = None,
    data_dir: DataDir = None,
) -> None:
    """Run a non-mutating staged check against the configured summary endpoint."""

    runtime_dir = _summary_data_dir(data_dir, create=False)
    try:
        configuration = current_configuration(runtime_dir)
    except SummaryConfigurationError as exc:
        typer.echo(f"Summary probe stopped: {exc}", err=True)
        raise typer.Exit(2) from exc
    target_url = base_url or (configuration.base_url if configuration else None)
    target_model = model or (configuration.model if configuration else None)
    if not target_url:
        typer.echo(
            "No summary endpoint is configured; provide --base-url or run summary configure first.",
            err=True,
        )
        raise typer.Exit(2)
    result = probe_openai_compatible(
        target_url,
        model=target_model,
        api_key=os.environ.get("CHATREVIEW_SUMMARY_API_KEY") or None,
    )
    _print_summary_probe(result)
    if not result.ok:
        raise typer.Exit(1)


@summary_app.command("use")
def summary_use(
    provider: Annotated[
        SummaryAgentId,
        typer.Argument(help="Summary agent: qwen, codex-cli, claude-cli, or gemini-cli."),
    ],
    data_dir: DataDir = None,
) -> None:
    """Select one allowlisted summary agent without touching credentials or the database."""

    runtime_dir = _summary_data_dir(data_dir)
    try:
        save_summary_agent(runtime_dir, provider)
    except ValueError as exc:
        # Keep a defensive runtime check even though Typer constrains the argument.
        typer.echo(f"Summary agent selection stopped: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"Selected summary agent: {provider}.")
    if provider == "qwen":
        typer.echo("Run summary probe to verify the configured OpenAI-compatible endpoint.")
    else:
        typer.echo("The agent will use its existing login when the next summary run starts.")


@app.command("init")
def initialize(
    output: Annotated[
        Path,
        typer.Option("--output", help="Environment file to create."),
    ] = Path(".chatreview/archive.env"),
    database_url: Annotated[
        str | None,
        typer.Option(help="PostgreSQL URL written to the local environment file."),
    ] = None,
    role: Annotated[
        Literal["central", "writer"],
        typer.Option(help="Central nodes host the UI/database; writer nodes only ingest local sources."),
    ] = "central",
    network: Annotated[
        Literal["auto", "tailscale", "loopback"],
        typer.Option(help="Central-node bind policy. Auto prefers an active Tailscale interface."),
    ] = "auto",
) -> None:
    """Create private central-node or remote-writer configuration."""

    if output.exists():
        typer.echo(f"Refusing to overwrite existing configuration: {output}", err=True)
        raise typer.Exit(2)
    if role == "writer":
        database_url = database_url or os.environ.get("CHATREVIEW_DATABASE_URL")
        if not database_url:
            raise typer.BadParameter("writer nodes require --database-url or CHATREVIEW_DATABASE_URL")
        network_values: dict[str, str] = {}
    else:
        identity = None if network == "loopback" else _tailscale_identity()
        if network == "tailscale" and identity is None:
            raise typer.BadParameter("--network tailscale requires one active Tailscale IPv4 address")
        bind_address, public_host = identity or ("127.0.0.1", "127.0.0.1")
        network_values = {
            "CHATREVIEW_DB_BIND_ADDRESS": bind_address,
            "CHATREVIEW_DB_PORT": "54329",
            "CHATREVIEW_PUBLIC_DATABASE_HOST": public_host,
            "CHATREVIEW_WEB_TAILSCALE_ONLY": "1" if identity else "0",
        }
        if database_url is None:
            password = secrets.token_hex(24)
            database_url = f"postgresql://chatreview:{password}@{bind_address}:54329/chatreview"
            network_values["CHATREVIEW_POSTGRES_PASSWORD"] = password

    output.parent.mkdir(parents=True, exist_ok=True)
    values = {
        "CHATREVIEW_DATABASE_URL": database_url,
        "CHATREVIEW_MACHINE_ID": str(uuid4()),
        "CHATREVIEW_MACHINE_NAME": platform.node() or "local-machine",
        "CHATREVIEW_NODE_ROLE": role,
        "CHATREVIEW_CODEX_ROOTS": json.dumps([str(Path.home() / ".codex")]),
        "CHATREVIEW_CLAUDE_ROOTS": json.dumps([str(Path.home() / ".claude")]),
        "CHATREVIEW_GEMINI_ROOTS": json.dumps([str(Path.home() / ".gemini")]),
        "CHATREVIEW_OPENCODE_ROOTS": json.dumps([
            str(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "opencode")
        ]),
        "CHATREVIEW_GIT_ROOTS": json.dumps([str(Path.home() / "Projects")]),
        "CHATREVIEW_ENABLE_GIT": "1",
        "CHATREVIEW_ENABLE_SUMMARIES": "0",
        **network_values,
    }
    content = "\n".join(f"export {key}={shlex.quote(value)}" for key, value in values.items()) + "\n"
    output.write_text(content, encoding="utf-8")
    output.chmod(0o600)
    typer.echo(f"Created {output} with mode 600.")
    if role == "writer":
        typer.echo(f"Next: source {output} && uv run open-chat-reviewer db doctor")
        typer.echo("Then run scripts/chatreview-sync.sh; do not run migrations from a writer node.")
    else:
        if network_values["CHATREVIEW_WEB_TAILSCALE_ONLY"] == "1":
            typer.echo("Selected the active Tailscale interface for the bundled database and web UI.")
        typer.echo(
            f"Next: source {output} && docker compose up -d db && uv run open-chat-reviewer db migrate"
        )


@network_app.command("prepare-writers")
def network_prepare_writers(
    config: Annotated[
        Path,
        typer.Option("--config", help="Private central environment file."),
    ] = Path(".chatreview/archive.env"),
) -> None:
    """Bind the bundled database to this machine's private Tailscale address."""

    identity = tailscale_identity()
    if identity is None:
        typer.echo(
            "Central network preparation stopped: install and sign in to Tailscale first.",
            err=True,
        )
        raise typer.Exit(1)
    try:
        result = prepare_central_network(config, identity)
    except CentralNetworkError as exc:
        typer.echo(f"Central network preparation stopped: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Writer database endpoint: {result.database_endpoint}")
    typer.echo("Private configuration updated without printing its database URL or password.")
    typer.echo("Restart the Open Chat Reviewer web service, then return to Setup and refresh.")


@writer_app.command("install")
def writer_install(
    config: Annotated[
        Path,
        typer.Argument(help="Private writer .env file created on the central machine."),
    ],
    data_dir: DataDir = None,
    run_sync: Annotated[
        bool,
        typer.Option("--sync/--no-sync", help="Run the first resumable sync after checks."),
    ] = True,
    schedule: Annotated[
        bool,
        typer.Option(
            "--schedule/--no-schedule",
            help="Install the Linux or macOS three-hour writer schedule.",
        ),
    ] = True,
    history_since: Annotated[str | None, typer.Option(help="Earliest date, YYYY-MM-DD.")] = None,
    history_until: Annotated[str | None, typer.Option(help="Latest date, YYYY-MM-DD.")] = None,
) -> None:
    """Install a private config, verify sources, sync, and schedule the writer."""

    try:
        parsed_since = date.fromisoformat(history_since) if history_since else None
        parsed_until = date.fromisoformat(history_until) if history_until else None
    except ValueError as exc:
        raise typer.BadParameter("history dates must use YYYY-MM-DD") from exc
    try:
        result = install_writer(
            WriterInstallPlan(
                config_path=config,
                data_dir=data_dir or Path(".chatreview"),
                run_sync=run_sync,
                install_schedule=schedule,
                history_since=parsed_since,
                history_until=parsed_until,
            )
        )
    except WriterInstallError as exc:
        typer.echo(f"Writer installation stopped: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Writer `{result.machine_name}` is installed.")
    typer.echo(f"Private configuration: {result.config_path}")
    if result.synced:
        typer.echo("The first resumable sync completed.")
    if result.schedule:
        typer.echo(f"Automatic sync: {result.schedule}.")


def _doctor(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
) -> None:
    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    checks: list[tuple[str, bool, str, bool]] = [
        ("Python >= 3.12", sys.version_info >= (3, 12), sys.version.split()[0], True),
    ]
    root_checks = {
        "codex": lambda root: (
            (root / "sessions").is_dir()
            or (root / "archived_sessions").is_dir()
            or (root / "history.jsonl").is_file()
        ),
        "claude": claude_root_has_input,
        "gemini": lambda root: bool(GeminiAdapter(root).discover()),
        "opencode": lambda root: (root / "opencode.db").is_file(),
        "git": lambda root: root.is_dir(),
    }
    labels = {
        "codex": "Codex sessions",
        "claude": "Claude projects",
        "gemini": "Gemini conversations",
        "opencode": "OpenCode conversations",
        "git": "Git projects",
    }
    for provider in ("codex", "claude", "gemini", "opencode", "git"):
        roots = settings.roots_for(provider)
        if not roots:
            checks.append((labels[provider], False, "disabled (no folders configured)", False))
            continue
        for index, root in enumerate(roots, start=1):
            suffix = f" {index}/{len(roots)}" if len(roots) > 1 else ""
            checks.append((f"{labels[provider]}{suffix}", root_checks[provider](root), str(root), False))
    try:
        report = database_doctor(settings.database_url)
        database_ok = {"vector", "pg_trgm"}.issubset(report.extensions)
        detail = (
            f"PostgreSQL {report.server_version}; {report.database}; "
            f"vector {report.extensions.get('vector', 'missing')}; "
            f"pg_trgm {report.extensions.get('pg_trgm', 'missing')}; "
            f"{report.migration_count} migrations"
        )
        checks.append(("PostgreSQL archive", database_ok, detail, True))
    except Exception as exc:
        checks.append(("PostgreSQL archive", False, f"{type(exc).__name__}: {exc}", True))
    semantic_modules = all(
        importlib.util.find_spec(name) is not None for name in ("hdbscan", "sentence_transformers", "umap")
    )
    checks.append(
        (
            "Semantic dependencies",
            semantic_modules,
            "installed" if semantic_modules else "optional: uv sync --extra semantic",
            False,
        )
    )
    web_dist = Path(__file__).resolve().parents[2] / "web" / "dist" / "index.html"
    checks.append(("Browser assets", web_dist.is_file(), str(web_dist), False))
    failures = 0
    for name, passed, detail, required in checks:
        marker = "OK" if passed else "FAIL" if required else "INFO"
        typer.echo(f"[{marker:4}] {name}: {detail}")
        failures += int(required and not passed)
    if failures:
        raise typer.Exit(1)


@app.command()
def doctor(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
) -> None:
    """Check PostgreSQL, source roots, optional search support, and UI assets."""

    _doctor(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)


@db_app.command("doctor")
def db_doctor(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
) -> None:
    """Check database connectivity and the surrounding installation."""

    _doctor(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)


@db_app.command("migrate")
def db_migrate(data_dir: DataDir = None) -> None:
    """Apply ordered, checksum-guarded PostgreSQL migrations."""

    applied = migrate(_settings(data_dir, None, None).database_url)
    typer.echo(
        f"Applied {len(applied)} migration(s): {', '.join(applied) if applied else 'already current'}."
    )


@db_app.command("suspend-search-indexes")
def db_suspend_search_indexes(data_dir: DataDir = None) -> None:
    """Drop reproducible indexes before a very large initial import."""

    changed = suspend_search_indexes(_settings(data_dir, None, None).database_url)
    typer.echo(f"Suspended {len(changed)} reproducible search indexes.")


@db_app.command("rebuild-search-indexes")
def db_rebuild_search_indexes(data_dir: DataDir = None) -> None:
    """Concurrently rebuild lexical, trigram, and vector indexes."""

    changed = rebuild_search_indexes(_settings(data_dir, None, None).database_url)
    typer.echo(f"Rebuilt {len(changed)} reproducible search indexes.")


@db_app.command("rebuild-lexical-indexes")
def db_rebuild_lexical_indexes(data_dir: DataDir = None) -> None:
    """Concurrently rebuild only lexical and trigram indexes."""

    changed = rebuild_lexical_indexes(_settings(data_dir, None, None).database_url)
    typer.echo(f"Rebuilt {len(changed)} lexical and trigram indexes.")


@app.command()
def inventory(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
    include_git: Annotated[
        bool,
        typer.Option("--git/--no-git", envvar="CHATREVIEW_ENABLE_GIT"),
    ] = True,
    deep: Annotated[bool, typer.Option(help="Inspect all records rather than a sample.")] = False,
    sample_lines: Annotated[int, typer.Option(min=1)] = 200,
) -> None:
    """Profile discovered chat files, optional Git evidence, and current coverage."""

    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    adapters = _adapters(settings, include_git=include_git)
    for adapter in adapters:
        prepare = getattr(adapter, "prepare", None)
        if callable(prepare):
            prepare()
    report = build_inventory(settings, adapters, deep=deep, sample_lines=sample_lines)
    json_path, markdown_path = write_inventory(settings, report)
    typer.echo(f"Discovered {report['total_files']:,} files / {_human_bytes(report['total_bytes'])}.")
    typer.echo(f"JSON: {json_path}")
    typer.echo(f"Markdown: {markdown_path}")


@app.command("ingest", deprecated=True)
@app.command("sync")
def sync_command(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
    provider: Annotated[list[str] | None, typer.Option("--provider")] = None,
    include_git: Annotated[
        bool,
        typer.Option("--git/--no-git", envvar="CHATREVIEW_ENABLE_GIT"),
    ] = True,
    force: Annotated[bool, typer.Option()] = False,
    batch_lines: Annotated[int, typer.Option(min=10)] = 1000,
    progress_every: Annotated[int, typer.Option(min=1)] = 25,
    workers: Annotated[int, typer.Option(min=1)] = 1,
    shard_index: Annotated[int, typer.Option(min=0)] = 0,
    shard_count: Annotated[int, typer.Option(min=1)] = 1,
    history_since: Annotated[
        str | None,
        typer.Option(
            "--history-since",
            help="Include conversation sources from this UTC date (YYYY-MM-DD), inclusive.",
        ),
    ] = None,
    history_until: Annotated[
        str | None,
        typer.Option(
            "--history-until",
            help="Include conversation sources through this UTC date (YYYY-MM-DD), inclusive.",
        ),
    ] = None,
) -> None:
    """Incrementally sync read-only source directories into PostgreSQL."""

    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    providers = _provider_selection(provider, include_git=include_git)
    if shard_index >= shard_count:
        raise typer.BadParameter("--shard-index must be less than --shard-count")
    if workers > 1 and (shard_index != 0 or shard_count != 1):
        raise typer.BadParameter("--workers cannot be combined with explicit shard options")
    try:
        history_scope = HistoryScope(history_since, history_until)
    except (TypeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if (providers is None or "gemini" in providers) and not GeminiAdapter(
        settings.roots_for("gemini")
    ).discover():
        typer.echo(
            "Gemini: no local session/history documents were found; if Gemini CLI did not "
            "retain them, an export or supported API source is required."
        )
    summary = sync_sources(
        settings,
        providers=providers,
        force=force,
        batch_lines=batch_lines,
        progress_every=progress_every,
        workers=workers,
        shard_index=shard_index,
        shard_count=shard_count,
        history_since=history_scope.since,
        history_until=history_scope.until,
        progress=typer.echo,
    )
    if history_scope.active:
        typer.echo(
            "History scope: "
            f"{history_scope.since or 'earliest'} through {history_scope.until or 'latest'}; "
            f"{summary.excluded_files:,} sources excluded before persistence; "
            f"{summary.aggregate_files:,} aggregate history files retained; "
            f"{summary.mtime_bound_files:,} sources selected/bounded by UTC mtime."
        )
    typer.echo(
        "Sync complete: "
        f"{summary.processed_files:,} processed, {summary.skipped_files:,} unchanged, "
        f"{summary.events:,} events, {summary.text_units:,} text units, "
        f"{summary.parse_errors:,} parse errors, {_human_bytes(summary.bytes_read)} read."
    )


@app.command("episodes")
def episodes_command(
    data_dir: DataDir = None,
    force: Annotated[bool, typer.Option()] = False,
) -> None:
    """Derive incremental goal-attempt-result episodes from canonical events."""

    settings = _settings(data_dir, None, None)
    summary = EpisodeBuilder(settings, progress=typer.echo).run(force=force)
    output = settings.reports_dir / "episode-derivation.md"
    write_episode_summary(output, summary)
    typer.echo(
        f"Episodes: {summary.episodes:,}; {summary.rebuilt_sessions:,} sessions rebuilt, "
        f"{summary.reused_sessions:,} reused. Report: {output}"
    )


@app.command("refresh")
def refresh_command(
    data_dir: DataDir = None,
    force: Annotated[bool, typer.Option()] = False,
) -> None:
    """Refresh deterministic episodes and workload intervals after a sync."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        before = automation_status(connection)
    if not before["refresh"]["safe"]:
        typer.echo("Refresh blocked: " + "; ".join(before["blocking_reasons"]), err=True)
        raise typer.Exit(75)
    actions: list[str] = []
    if force or before["refresh"]["needs_episodes"]:
        result = EpisodeBuilder(settings, progress=typer.echo).run(force=force)
        actions.append("episodes(reused)" if result.reused else "episodes")
    with database(settings.database_url, read_only=True) as connection:
        after_episodes = automation_status(connection)
    if force or after_episodes["refresh"]["needs_timesheet"]:
        with database(settings.database_url) as connection:
            result = build_timesheet(connection, cutoff=datetime.now(UTC), force=force)
        actions.append("timesheet(reused)" if result.reused else "timesheet")
    if force or after_episodes["refresh"]["needs_token_costs"]:
        costs = build_token_costs(settings.database_url, force=force)
        if costs["enabled"]:
            actions.append("token-costs(reused)" if costs["reused"] else "token-costs")
    typer.echo("Refresh complete: " + (", ".join(actions) if actions else "already current"))


@resume_app.command("refresh")
def resume_refresh_command(
    data_dir: DataDir = None,
    days: Annotated[int, typer.Option(min=1, max=365)] = 30,
    hours: Annotated[int | None, typer.Option(min=1, max=8760)] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 40,
    per_project_limit: Annotated[int, typer.Option(min=1, max=20)] = 3,
    provider: Annotated[str | None, typer.Option(help="Provider kind override.")] = None,
    model: Annotated[str | None, typer.Option(help="Model identifier override.")] = None,
    base_url: Annotated[str | None, typer.Option(help="Provider base URL override.")] = None,
    force: Annotated[bool, typer.Option()] = False,
) -> None:
    """Summarize recent work threads through the configured model provider."""

    settings = _settings(data_dir, None, None)
    try:
        model_adapter = ProviderResumeModel(
            provider_from_environment(
                provider=provider or selected_provider_kind(settings.data_dir),
                model_name=model,
                base_url=base_url,
                runtime_root=settings.data_dir / "cli-runs",
                config_dir=settings.data_dir,
            )
        )
        summary = ResumeSurfaceRefresher(
            settings.database_url,
            model_adapter,
            progress=typer.echo,
        ).run(
            days=days,
            hours=hours,
            limit=limit,
            per_project_limit=per_project_limit,
            force=force,
        )
    except (ResumeError, SummaryProviderError) as exc:
        typer.echo(f"Resume refresh failed: {exc}", err=True)
        raise typer.Exit(75) from exc
    typer.echo(
        f"Resume refresh {summary.status}: {summary.generated:,} generated, "
        f"{summary.reused:,} reused, {summary.failed:,} failed."
    )


@resume_app.command("status")
def resume_status_command(
    data_dir: DataDir = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 200,
) -> None:
    """Print the current public resume-card payload."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        result = list_resume_surfaces(connection, limit=limit)
    typer.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))


@semantic_app.command("refresh")
def semantic_refresh_command(
    data_dir: DataDir = None,
    profile: Annotated[Literal["conversation", "episodes"], typer.Option()] = "conversation",
    model: Annotated[str, typer.Option()] = DEFAULT_EMBEDDING_MODEL,
    model_revision: Annotated[str, typer.Option()] = DEFAULT_MODEL_REVISION,
    dimensions: Annotated[int, typer.Option(min=32, max=4096)] = 512,
    window_chars: Annotated[int, typer.Option(min=500, max=50_000)] = 6000,
    overlap_events: Annotated[int, typer.Option(min=0, max=20)] = 1,
    batch_size: Annotated[int, typer.Option(min=1, max=1024)] = 16,
    device: Annotated[str | None, typer.Option()] = None,
    include_reasoning: Annotated[
        bool,
        typer.Option("--reasoning/--no-reasoning", help="Include readable reasoning text."),
    ] = True,
    include_reasoning_summaries: Annotated[
        bool,
        typer.Option(
            "--reasoning-summaries/--no-reasoning-summaries",
            help="Include provider reasoning-summary text.",
        ),
    ] = False,
    include_tool_content: Annotated[
        bool,
        typer.Option("--tool-content/--no-tool-content", help="Include tool inputs and outputs."),
    ] = False,
    include_context: Annotated[
        bool,
        typer.Option("--context/--no-context", help="Include context and compaction summaries."),
    ] = True,
    provider: Annotated[list[str] | None, typer.Option("--provider")] = None,
    project: Annotated[list[str] | None, typer.Option("--project")] = None,
    date_from: Annotated[str | None, typer.Option(help="Earliest event date (YYYY-MM-DD).")] = None,
    date_to: Annotated[str | None, typer.Option(help="Latest event date (YYYY-MM-DD).")] = None,
    offline: Annotated[bool, typer.Option()] = False,
    force: Annotated[bool, typer.Option()] = False,
) -> None:
    """Build an optional pgvector semantic index and projection."""

    settings = _settings(data_dir, None, None)
    try:
        policy = SemanticPolicy(
            include_reasoning=include_reasoning,
            include_reasoning_summaries=include_reasoning_summaries,
            include_tool_content=include_tool_content,
            include_context=include_context,
            providers=tuple(provider or ()),
            projects=tuple(project or ()),
            date_from=date_from,
            date_to=date_to,
        )
    except (TypeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    summary = SemanticDeriver(settings, progress=typer.echo).run(
        DeriveOptions(
            profile=profile,
            model_name=model,
            model_revision=model_revision,
            dimensions=dimensions,
            window_chars=window_chars,
            overlap_events=overlap_events,
            batch_size=batch_size,
            device=device,
            offline=offline,
            force=force,
            policy=policy,
        )
    )
    typer.echo(
        f"Semantic run {summary.run_key}: {summary.windows:,} windows, "
        f"{summary.clusters:,} clusters{' (reused)' if summary.reused else ''}."
    )


@semantic_app.command("status")
def semantic_status_command(data_dir: DataDir = None) -> None:
    """List available semantic runs."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        result = list_semantic_runs(connection)
    typer.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))


@app.command("status")
def status_command(data_dir: DataDir = None) -> None:
    """Print archive, freshness, and next-action status as JSON."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        result = automation_status(connection)
    typer.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))


@app.command("search")
def search_command(
    query: Annotated[str, typer.Argument()],
    data_dir: DataDir = None,
    mode: Annotated[Literal["lexical", "semantic", "hybrid"], typer.Option()] = "lexical",
    provider: Annotated[str | None, typer.Option()] = None,
    project: Annotated[str | None, typer.Option()] = None,
    role: Annotated[str | None, typer.Option()] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 50,
) -> None:
    """Search exact indexed text, optional embeddings, or both."""

    settings = _settings(data_dir, None, None)
    filters = SearchFilters(provider=provider, project=project, role=role)
    with database(settings.database_url, read_only=True) as connection:
        lexical = lexical_search(connection, query, filters=filters, limit=limit)
        semantic = []
        if mode in {"semantic", "hybrid"}:
            semantic = SemanticSearchService(settings).search(
                connection,
                query,
                filters=filters,
                limit=limit,
            )
    results = (
        reciprocal_rank_fusion(lexical, semantic, limit=limit)
        if mode == "hybrid"
        else lexical
        if mode == "lexical"
        else semantic
    )
    typer.echo(json.dumps({"query": query, "mode": mode, "results": results}, indent=2, default=str))


@app.command("review")
def review_command(
    data_dir: DataDir = None,
    query: Annotated[str | None, typer.Option("--query", "-q")] = None,
    mode: Annotated[Literal["lexical", "semantic", "hybrid"], typer.Option()] = "lexical",
    limit: Annotated[int, typer.Option(min=1, max=500)] = 50,
    include_reviewed: Annotated[bool, typer.Option()] = False,
) -> None:
    """Step through a terminal review queue and apply stable labels."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url) as connection:
        queue = build_review_queue(
            connection,
            settings,
            query=query,
            mode=mode,
            limit=limit,
            unreviewed_only=not include_reviewed,
        )
        if not queue:
            typer.echo("No matching review evidence was found.")
            return
        labels = {row["name"] for row in available_labels(connection)}
        typer.echo("Enter a label name, 'note', 'skip', or 'quit'.")
        for position, item in enumerate(queue, start=1):
            typer.echo(f"\n[{position}/{len(queue)}] {item['provider']} · {item['heading']}")
            typer.echo(textwrap.shorten(str(item["preview"]), width=2_000, placeholder=" …"))
            action = typer.prompt("Action", default="skip").strip()
            if action == "quit":
                return
            if action == "skip":
                continue
            label = None if action == "note" else action
            if label is not None and label not in labels:
                typer.echo("Unknown label; skipped.")
                continue
            note = typer.prompt("Note (optional)", default="", show_default=False)
            save_review(
                connection,
                target_type=item["target_type"],
                target_key=item["target_key"],
                label=label,
                note=note or None,
            )


@app.command("annotate")
def annotate_command(
    target_type: Annotated[Literal["session", "event", "window", "episode"], typer.Argument()],
    target_key: Annotated[str, typer.Argument()],
    data_dir: DataDir = None,
    label: Annotated[str | None, typer.Option()] = None,
    note: Annotated[str | None, typer.Option()] = None,
    state: Annotated[Literal["unreviewed", "reviewing", "reviewed"], typer.Option()] = "reviewed",
) -> None:
    """Apply one label or note to a stable archive target."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url) as connection:
        try:
            saved = save_review(
                connection,
                target_type=target_type,
                target_key=target_key,
                label=label,
                note=note,
                review_state=state,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(saved, indent=2, default=str))


@app.command("list-labels")
def list_labels(data_dir: DataDir = None) -> None:
    """List the review label taxonomy and usage counts."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        labels = available_labels(connection)
    typer.echo(json.dumps(labels, indent=2, default=str))


@app.command("export")
def export_command(
    output: Annotated[Path, typer.Argument()],
    data_dir: DataDir = None,
    query: Annotated[str | None, typer.Option("--query", "-q")] = None,
    session_id: Annotated[int | None, typer.Option()] = None,
    label: Annotated[str | None, typer.Option()] = None,
    format: Annotated[Literal["markdown", "jsonl", "csv"], typer.Option()] = "markdown",
    limit: Annotated[int, typer.Option(min=1, max=5000)] = 1000,
) -> None:
    """Export a selected, provenance-linked evidence set."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        try:
            records = collect_evidence(
                connection,
                query=query,
                session_id=session_id,
                label=label,
                limit=limit,
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    write_export(output, records, format)
    typer.echo(f"Wrote {len(records):,} records to {output}.")


@app.command("report")
def report_command(
    data_dir: DataDir = None,
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    top: Annotated[int, typer.Option(min=1, max=200)] = 30,
    min_sessions: Annotated[int, typer.Option(min=1)] = 2,
) -> None:
    """Generate a baseline archive review without model-authored causality."""

    settings = _settings(data_dir, None, None)
    output = output or settings.reports_dir / "baseline-review.md"
    with database(settings.database_url, read_only=True) as connection:
        content = build_baseline_report(connection, top=top, min_sessions=min_sessions)
    write_baseline_report(output, content)
    typer.echo(f"Wrote baseline review report to {output}.")


@timesheets_app.command("build")
def timesheets_build(
    data_dir: DataDir = None,
    cutoff: Annotated[datetime | None, typer.Option()] = None,
    force: Annotated[bool, typer.Option()] = False,
) -> None:
    """Build a versioned, overlap-aware activity interval snapshot."""

    settings = _settings(data_dir, None, None)
    with database(settings.database_url) as connection:
        summary = build_timesheet(connection, cutoff=cutoff or datetime.now(UTC), force=force)
    typer.echo(
        f"Timesheet {summary.snapshot_key}: {summary.intervals:,} intervals, "
        f"{summary.total_seconds / 3600:,.3f} hours."
    )


@timesheets_app.command("export")
def timesheets_export(
    output: Annotated[Path, typer.Argument()],
    data_dir: DataDir = None,
    format: Annotated[Literal["csv", "markdown", "json"], typer.Option()] = "csv",
    date_from: Annotated[str | None, typer.Option()] = None,
    date_to: Annotated[str | None, typer.Option()] = None,
    financial_year: Annotated[str | None, typer.Option("--financial-year")] = None,
    contributor: Annotated[str | None, typer.Option()] = None,
    project: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Export workload intervals plus a hash manifest."""

    settings = _settings(data_dir, None, None)
    try:
        parsed_from = date.fromisoformat(date_from) if date_from else None
        parsed_to = date.fromisoformat(date_to) if date_to else None
    except ValueError as exc:
        raise typer.BadParameter("dates must use YYYY-MM-DD") from exc
    if financial_year:
        fy_start, fy_end = financial_year_dates(financial_year)
        parsed_from = parsed_from or fy_start
        parsed_to = parsed_to or fy_end
    filters = TimesheetFilters(
        date_from=parsed_from,
        date_to=parsed_to,
        contributor=contributor,
        project=project,
    )
    with database(settings.database_url) as connection:
        result = export_timesheet(connection, format=format, filters=filters)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(result.content)
    manifest_path = output.with_suffix(output.suffix + ".manifest.json")
    manifest_path.write_text(json.dumps(result.manifest, indent=2, sort_keys=True) + "\n")
    typer.echo(f"Wrote {output} and {manifest_path}.")


@worker_app.command("once")
def worker_once(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
    provider: Annotated[list[str] | None, typer.Option("--provider")] = None,
    include_git: Annotated[
        bool,
        typer.Option("--git/--no-git", envvar="CHATREVIEW_ENABLE_GIT"),
    ] = True,
    sync_workers: Annotated[int, typer.Option(min=1)] = 1,
    summaries: Annotated[
        bool | None,
        typer.Option("--summaries/--no-summaries", envvar="CHATREVIEW_ENABLE_SUMMARIES"),
    ] = None,
    summary_hours: Annotated[int, typer.Option(min=1, max=8760)] = 24,
) -> None:
    """Run one complete sync, episode, workload, and optional summary cycle."""

    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    result = run_cycle(
        settings,
        providers=_provider_selection(provider, include_git=include_git),
        sync_workers=sync_workers,
        summaries=summaries,
        summary_hours=summary_hours,
        progress=typer.echo,
    )
    typer.echo(json.dumps(asdict(result) if result else {"status": "already-running"}, indent=2, default=str))


@worker_app.command("run")
def worker_run(
    data_dir: DataDir = None,
    codex_root: CodexRoot = None,
    claude_root: ClaudeRoot = None,
    gemini_root: GeminiRoot = None,
    git_root: GitRoot = None,
    opencode_root: OpenCodeRoot = None,
    provider: Annotated[list[str] | None, typer.Option("--provider")] = None,
    include_git: Annotated[
        bool,
        typer.Option("--git/--no-git", envvar="CHATREVIEW_ENABLE_GIT"),
    ] = True,
    interval: Annotated[int, typer.Option(min=60, envvar="CHATREVIEW_SYNC_INTERVAL")] = 900,
    sync_workers: Annotated[int, typer.Option(min=1)] = 1,
    summaries: Annotated[
        bool | None,
        typer.Option("--summaries/--no-summaries", envvar="CHATREVIEW_ENABLE_SUMMARIES"),
    ] = None,
    summary_hours: Annotated[int, typer.Option(min=1, max=8760)] = 24,
) -> None:
    """Run complete cycles on an interval until SIGINT or SIGTERM."""

    settings = _settings(data_dir, codex_root, claude_root, gemini_root, git_root, opencode_root)
    run_forever(
        settings,
        interval_seconds=interval,
        providers=_provider_selection(provider, include_git=include_git),
        sync_workers=sync_workers,
        summaries=summaries,
        summary_hours=summary_hours,
        progress=typer.echo,
    )


@app.command("serve")
def serve(
    data_dir: DataDir = None,
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8765,
    open_browser: Annotated[bool, typer.Option("--open")] = False,
    reload: Annotated[bool, typer.Option()] = False,
) -> None:
    """Serve the local UI and read/write review API."""

    if host not in {"127.0.0.1", "localhost", "::1"}:
        typer.echo("Warning: this exposes private transcript data beyond loopback.")
    settings = replace(_settings(data_dir, None, None), host=host, port=port)
    application = create_app(settings)
    if open_browser:
        import threading

        threading.Timer(0.8, lambda: webbrowser.open(f"http://{host}:{port}")).start()
    import uvicorn

    uvicorn.run(application, host=host, port=port, reload=reload)


@app.command("build-web", hidden=True)
def build_web() -> None:
    """Build browser assets with the checked-in Bun lockfile."""

    web_dir = Path(__file__).resolve().parents[2] / "web"
    subprocess.run(["bun", "install", "--frozen-lockfile"], cwd=web_dir, check=True)
    subprocess.run(["bun", "run", "build"], cwd=web_dir, check=True)


def _human_bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TiB"


@token_costs_app.command("import-prices")
def token_prices_import(path: Path, data_dir: DataDir = None) -> None:
    """Validate, import and activate an immutable operator price book JSON file."""
    settings = _settings(data_dir, None, None)
    try:
        with database(settings.database_url) as connection:
            result = import_price_book(connection, json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(result))


@token_costs_app.command("backfill")
def token_usage_backfill(data_dir: DataDir = None, force: bool = False) -> None:
    """Resume usage extraction from retained raw archives, without source filesystem reads."""
    settings = _settings(data_dir, None, None)
    typer.echo(json.dumps(backfill_usage(settings.database_url, force=force)))


@token_costs_app.command("build")
def token_costs_build(data_dir: DataDir = None, force: bool = False) -> None:
    """Build or reuse a cost snapshot for the active price book."""
    settings = _settings(data_dir, None, None)
    typer.echo(json.dumps(build_token_costs(settings.database_url, force=force)))


@token_costs_app.command("status")
def token_costs_status(data_dir: DataDir = None) -> None:
    """Read pricing, coverage and snapshot freshness without refreshing anything."""
    settings = _settings(data_dir, None, None)
    with database(settings.database_url, read_only=True) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        result = token_cost_report(connection)
    typer.echo(json.dumps(result, default=str))


if __name__ == "__main__":
    app()
