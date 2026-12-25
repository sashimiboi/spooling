"""Spooling CLI - track and search your AI coding assistant sessions."""

import re

import click
from rich.console import Console
from rich.table import Table
from rich.panel import Panel

console = Console()


def _clean_project(name: str) -> str:
    """Turn '-Users-username-path-to-project' into '~/path/to/project'."""
    return re.sub(r"-Users-[^-]+-", "~/", name).replace("-", "/")


@click.group()
@click.version_option(package_name="spooling")
def cli():
    """Spooling - local session tracker for AI coding assistants."""
    pass


@cli.command()
def init():
    """Check database connection and show provider status."""
    from spooling.db import check_db
    from spooling.providers import get_all_providers

    console.print(Panel("[bold]Spooling[/bold] - Session Tracker", style="blue"))

    # Check DB
    from spooling.config import DB_PATH
    if check_db():
        console.print(f"[green]Database ready[/green] [dim]({DB_PATH})[/dim]")
    else:
        console.print(f"[red]Cannot open database at {DB_PATH}.[/red]")
        console.print("  Check that the directory is writable.")
        return

    # Check all providers
    providers = get_all_providers()
    table = Table(show_lines=False, title="Providers")
    table.add_column("Provider", style="cyan")
    table.add_column("Status")
    table.add_column("Path", style="dim")

    for type_id, provider in providers.items():
        available = provider.is_available()
        status = "[green]available[/green]" if available else "[dim]not found[/dim]"
        if provider.is_remote:
            path_str = "[dim](remote API)[/dim]"
        else:
            if available:
                files = provider.discover_session_files()
                status = f"[green]{len(files)} session files[/green]"
            path_str = str(provider.resolved_data_path())
        table.add_row(provider.name, status, path_str)

    console.print(table)
    console.print("\nRun [bold]spooling sync[/bold] to ingest sessions from all available providers.")


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def doctor(as_json):
    """Diagnose local setup, provider detection, and cloud login."""
    import json as _json
    import platform, shutil
    from spooling.db import check_db
    from spooling.config import DB_PATH
    from spooling.providers import get_all_providers
    from spooling.cloud import _load_config, _api_base

    cfg = _load_config()
    report = {
        "os": platform.system(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "db_path": str(DB_PATH),
        "db_ok": check_db(),
        "cloud_logged_in": bool(cfg.get("api_key")),
        "cloud_api": _api_base(),
        "cloud_last_push_at": cfg.get("last_push_at"),
        "cloud_last_pull_at": cfg.get("last_pull_at"),
        "providers": [],
    }
    for type_id, provider in get_all_providers().items():
        item = {"id": type_id, "name": provider.name, "remote": provider.is_remote}
        if provider.is_remote:
            item["available"] = False
            item["path"] = None
        else:
            try:
                p = provider.resolved_data_path()
                item["path"] = str(p)
                item["path_exists"] = p.exists()
            except Exception as e:
                item["path"] = None
                item["path_exists"] = False
                item["path_error"] = str(e)
            item["available"] = provider.is_available()
            if item["available"]:
                try:
                    item["session_files"] = len(provider.discover_session_files())
                except Exception as e:
                    item["session_files_error"] = str(e)
        report["providers"].append(item)

    if as_json:
        click.echo(_json.dumps(report, indent=2))
        return

    console.print(Panel("[bold]Spooling doctor[/bold]", style="blue"))
    console.print(f"OS: [cyan]{report['os']}[/cyan] ({report['platform']})  Python {report['python']}")
    console.print(f"DB: {'[green]ok[/green]' if report['db_ok'] else '[red]error[/red]'} [dim]{DB_PATH}[/dim]")
    if report["cloud_logged_in"]:
        console.print(f"Cloud: [green]logged in[/green] -> {report['cloud_api']}")
    else:
        console.print("Cloud: [yellow]not logged in[/yellow] (run `spooling login`)")

    table = Table(show_lines=False, title="Provider detection")
    table.add_column("Provider", style="cyan")
    table.add_column("Status")
    table.add_column("Files", justify="right")
    table.add_column("Path", style="dim")
    for p in report["providers"]:
        if p["remote"]:
            table.add_row(p["name"], "[dim]remote[/dim]", "-", "(API)")
            continue
        if p.get("available"):
            status = "[green]available[/green]"
            files = str(p.get("session_files", "?"))
        elif p.get("path_exists"):
            status = "[yellow]path exists, no sessions[/yellow]"
            files = "0"
        else:
            status = "[dim]not found[/dim]"
            files = "-"
        table.add_row(p["name"], status, files, p.get("path") or "-")
    console.print(table)
    missing = [p["name"] for p in report["providers"] if not p["remote"] and not p.get("available")]
    if missing:
        console.print(f"[dim]Not detected (ok if not installed): {', '.join(missing)}[/dim]")
    console.print("[dim]Tip: set a custom path in ~/.config/spooling/paths.json (keyed by provider id).[/dim]")


@cli.command()
@click.option("--no-embed", is_flag=True, help="Skip embedding (faster sync)")
@click.option("--provider", "-p", default=None, help="Only sync a specific provider (claude-code, jsonl-session, codex, cursor, copilot, windsurf)")
@click.option("--reparse", is_flag=True, help="Re-read session files even if they look unchanged (rebuilds traces/spans)")
def sync(no_embed, provider, reparse):
    """Sync AI coding sessions to the database."""
    from spooling.ingest import sync as do_sync
    do_sync(embed=not no_embed, provider_filter=provider, reparse=reparse)


@cli.command()
@click.option("--no-backup", is_flag=True, help="Skip the pre-optimize database backup")
@click.option("--no-vacuum", is_flag=True, help="Skip VACUUM (faster, but doesn't reclaim disk space)")
@click.option("--no-embed", is_flag=True, help="Skip embedding messages that are missing chunks")
def optimize(no_backup, no_vacuum, no_embed):
    """Deduplicate and compact the local database.

    Removes duplicated tool-call rows left by older versions, truncates
    oversized previews, embeds any messages missing chunks, and VACUUMs.
    A backup is written next to the database first.
    """
    from spooling.optimize import optimize as run_optimize

    try:
        s = run_optimize(
            backup=not no_backup, vacuum=not no_vacuum, embed=not no_embed,
            log=lambda m: console.print(m),
        )
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise SystemExit(1)
    mb = lambda b: f"{b / 2**20:,.0f} MB"
    console.print(
        f"[green]Done.[/green] {mb(s['before_bytes'])} -> {mb(s['after_bytes'])} "
        f"({mb(s['before_bytes'] - s['after_bytes'])} reclaimed)"
    )


@cli.command()
def watch():
    """Watch for new session data and auto-sync."""
    from spooling.watcher import watch as do_watch
    do_watch()


@cli.command("login")
@click.option("--no-browser", is_flag=True, help="Print the approval link instead of opening it")
@click.option("--api-url", default=None, help="Override the Spooling Cloud API base")
@click.pass_context
def login(ctx, no_browser, api_url):
    """Sign in to Spooling Cloud through your browser (shortcut for `spooling cloud login`)."""
    from spooling.cloud import cloud_login
    ctx.invoke(cloud_login, key=None, api_url=api_url, no_browser=no_browser)


@cli.command()
@click.argument("query")
@click.option("-n", "--limit", default=10, help="Number of results")
@click.option("-p", "--project", default=None, help="Filter by project")
@click.option("--cloud", "cloud_mode", is_flag=True, help="Search cloud workspace instead of local DB")
def search(query, limit, project, cloud_mode):
    """Semantic search across session history."""
    if cloud_mode:
        from spooling.cloud import cloud_search
        results = cloud_search(query, limit=limit, project=project)
    else:
        from spooling.search import search as do_search
        results = do_search(query, limit=limit, project=project)

    if not results:
        console.print("[yellow]No results found.[/yellow]")
        return

    for i, r in enumerate(results, 1):
        source = r.get("_source", "local")
        similarity = f"{r['similarity']:.1%}"
        project_name = r["project"] or "unknown"
        role = r["role"]
        ts = r["timestamp"] or ""

        console.print(
            f"\n[bold]{i}.[/bold] [{similarity}] "
            f"[dim]{project_name}[/dim] "
            f"[{'green' if role == 'user' else 'blue'}]{role}[/{'green' if role == 'user' else 'blue'}] "
            f"[dim]{ts[:19]}[/dim]"
            + (f" [cyan](cloud)[/cyan]" if source == "cloud" else "")
        )
        console.print(
            f"   [dim]Session:[/dim] {r['title'] or '(untitled)'} "
            f"[cyan]{r['session_id']}[/cyan]"
            + (" [yellow](id match)[/yellow]" if r.get("match") == "session_id" else "")
        )
        if r.get("match") != "session_id":
            console.print(f"   {r['content']}")


@cli.command()
@click.option("--week", is_flag=True, help="Show weekly breakdown")
@click.option("--days", default=7, help="Number of days for daily stats")
@click.option("--cloud", "cloud_mode", is_flag=True, help="Show stats from cloud workspace")
def stats(week, days, cloud_mode):
    """Show usage statistics."""
    if cloud_mode:
        from spooling.cloud import cloud_stats
        data = cloud_stats()
        if not data:
            console.print("[yellow]No cloud stats available. Run 'spooling cloud login' first.[/yellow]")
            return
        console.print(Panel(
            f"Sessions: [bold]{data.get('sessions', 0)}[/bold]  |  "
            f"Cost: [bold]${float(data.get('cost', 0)):.2f}[/bold] est.",
            title="[bold]Spooling Cloud Overview[/bold]",
            style="cyan",
        ))
        return

    from spooling.stats import get_overview, get_daily_stats

    overview = get_overview()
    s = overview["summary"]

    if not s or s.get("total_sessions", 0) == 0:
        console.print("[yellow]No sessions synced yet. Run 'spooling sync' first.[/yellow]")
        return

    # Overview panel
    total_tokens = s["total_input_tokens"] + s["total_output_tokens"]
    console.print(Panel(
        f"Sessions: [bold]{s['total_sessions']}[/bold]  |  "
        f"Messages: [bold]{s['total_messages']}[/bold]  |  "
        f"Tool calls: [bold]{s['total_tool_calls']}[/bold]\n"
        f"Tokens: [bold]{total_tokens:,}[/bold] est.  |  "
        f"Cost: [bold]${float(s['total_cost_usd']):.2f}[/bold] est.",
        title="[bold]Spooling Overview[/bold]",
        style="blue",
    ))

    # Projects table
    if overview["projects"]:
        table = Table(title="Projects", show_lines=False)
        table.add_column("Project", style="cyan")
        table.add_column("Sessions", justify="right")
        table.add_column("Messages", justify="right")
        table.add_column("Est. Cost", justify="right")
        for p in overview["projects"][:10]:
            proj = _clean_project(p["project"])
            table.add_row(
                proj,
                str(p["sessions"]),
                str(int(p["messages"] or 0)),
                f"${float(p['cost'] or 0):.2f}",
            )
        console.print(table)

    # Top tools
    if overview["top_tools"]:
        table = Table(title="Top Tools", show_lines=False)
        table.add_column("Tool", style="magenta")
        table.add_column("Uses", justify="right")
        for t in overview["top_tools"][:10]:
            table.add_row(t["tool_name"], str(t["uses"]))
        console.print(table)

    # Daily stats
    if week or days:
        daily = get_daily_stats(days=days if not week else 7)
        if daily:
            table = Table(title=f"Daily Usage (last {days if not week else 7} days)", show_lines=False)
            table.add_column("Date")
            table.add_column("Sessions", justify="right")
            table.add_column("Messages", justify="right")
            table.add_column("Tool Calls", justify="right")
            table.add_column("Tokens", justify="right")
            table.add_column("Cost", justify="right")
            for d in daily:
                table.add_row(
                    str(d["day"]),
                    str(d["sessions"]),
                    str(int(d["messages"])),
                    str(int(d["tool_calls"])),
                    f"{int(d['total_tokens']):,}",
                    f"${float(d['cost']):.2f}",
                )
            console.print(table)

    # Recent sessions
    if overview["recent_sessions"]:
        table = Table(title="Recent Sessions", show_lines=False)
        table.add_column("Started", style="dim")
        table.add_column("Project", style="cyan")
        table.add_column("Title")
        table.add_column("Msgs", justify="right")
        table.add_column("Cost", justify="right")
        for r in overview["recent_sessions"]:
            proj = _clean_project(r["project"] or "")
            raw_ts = r["started_at"]
            if raw_ts and isinstance(raw_ts, str):
                from datetime import datetime as _dt
                try:
                    raw_ts = _dt.fromisoformat(raw_ts)
                except ValueError:
                    raw_ts = None
            ts = raw_ts.strftime("%m/%d %H:%M") if raw_ts else ""
            title = (r["title"] or "")[:50]
            table.add_row(
                ts, proj, title,
                str(r["message_count"]),
                f"${float(r['estimated_cost_usd'] or 0):.2f}",
            )
        console.print(table)


@cli.group()
def eval():
    """Run eval rubrics over traces/spans."""
    pass


@eval.command("list")
def eval_list():
    """List all eval rubrics."""
    from spooling.db import get_connection
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, name, kind, target_kind, description FROM eval_rubrics ORDER BY id"
    ).fetchall()
    conn.close()
    table = Table(title="Eval Rubrics")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Kind")
    table.add_column("Target")
    table.add_column("Description", style="dim")
    for r in rows:
        table.add_row(r["id"], r["name"], r["kind"], r["target_kind"], r["description"] or "")
    console.print(table)


@eval.command("run")
@click.option("--rubric", required=True, help="Rubric id")
@click.option("--trace", default=None, help="Run against a single trace id")
@click.option("--days", default=None, type=int, help="Run against all traces from the last N days")
def eval_run(rubric, trace, days):
    """Run a rubric against one trace or a batch."""
    from spooling.evals import run_rubric, run_rubric_bulk
    from datetime import datetime, timezone, timedelta

    if trace:
        result = run_rubric(rubric, trace)
        if result is None:
            console.print(f"[yellow]No eval recorded for {trace}[/yellow]")
        else:
            console.print(f"[green]Eval {result} recorded for {trace}[/green]")
        return

    since = None
    if days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    result = run_rubric_bulk(rubric, since=since)
    console.print(result)


@cli.command()
@click.option("--host", default=None, help="Host to bind to")
@click.option("--port", default=None, type=int, help="Port to bind to")
def serve(host, port):
    """Start the API server."""
    from spooling.config import UI_HOST
    from spooling.server import app
    import uvicorn

    h = host or UI_HOST
    p = port or 3002
    console.print(f"[bold]Spooling API[/bold] at http://{h}:{p}")
    uvicorn.run(app, host=h, port=p, log_level="warning")


@cli.group()
def otel():
    """Ingest OTel spans from external sources into Spooling."""
    pass


@otel.command("ingest")
@click.option("--file", "path", required=True, type=click.Path(exists=True), help="OTLP JSON export file")
@click.option("--provider", "provider_id", default="otel-remote", help="Provider id to tag the trace with")
@click.option("--project", default=None, help="Project name")
def otel_ingest(path, provider_id, project):
    """Ingest an OTLP/JSON spans file as a Spooling trace."""
    from spooling.remote_otel import ingest_otlp_json_file
    try:
        trace_id = ingest_otlp_json_file(path, provider_id=provider_id, project=project)
        console.print(f"[green]Ingested:[/green] {trace_id}")
    except Exception as e:
        console.print(f"[red]Ingest failed:[/red] {e}")
        raise SystemExit(1)


@otel.command("preview")
@click.option("--file", "path", required=True, type=click.Path(exists=True), help="OTLP JSON export file")
@click.option("--provider", "provider_id", default="otel-remote", help="Provider id")
@click.option("--project", default=None, help="Project name")
def otel_preview(path, provider_id, project):
    """Dry-run: show what an OTLP file would produce without writing to the DB."""
    from spooling.remote_otel import ingest_otlp_json_file
    import json as _json

    try:
        # Parse the file to get the trace object without persisting
        with open(path) as f:
            raw = _json.load(f)
        span_count = sum(
            len(rs.get("scopeSpans", [{}])[0].get("spans", []))
            for rs in raw.get("resourceSpans", [])
        ) if isinstance(raw, dict) else 0

        console.print(Panel(
            f"File:         [bold]{path}[/bold]\n"
            f"Provider:     {provider_id}\n"
            f"Project:      {project or '(none)'}\n"
            f"Resource span groups: {len(raw.get('resourceSpans', []))}\n"
            f"Total spans:  [bold]{span_count}[/bold]\n"
            f"\n[dim]Run without --dry-run equivalent: spooling otel ingest --file {path}[/dim]",
            title="[bold]OTel Preview (dry run)[/bold]",
            style="cyan",
        ))
    except Exception as e:
        console.print(f"[red]Preview failed:[/red] {e}")
        raise SystemExit(1)


@cli.group()
def experiment():
    """Create and run experiments (cases + judges)."""
    pass


@experiment.command("create")
@click.option("--file", "path", required=True, type=click.Path(exists=True), help="Path to a JSON spec")
def experiment_create(path):
    """Register an experiment from a JSON file."""
    from spooling.experiments import load_spec_from_file, create_experiment
    spec = load_spec_from_file(path)
    eid = create_experiment(spec)
    console.print(f"[green]Experiment created: {eid}[/green] ({spec.name})")


@experiment.command("list")
def experiment_list():
    """List experiments."""
    from spooling.experiments import list_experiments
    rows = list_experiments()
    if not rows:
        console.print("[yellow]No experiments yet. Create one with 'spooling experiment create --file ...'[/yellow]")
        return
    table = Table(title="Experiments")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Cases", justify="right")
    table.add_column("Evaluators", justify="right")
    table.add_column("Created", style="dim")
    for r in rows:
        table.add_row(
            r["id"], r["name"],
            str(r["case_count"]), str(r["evaluator_count"]),
            str(r["created_at"])[:19],
        )
    console.print(table)


@experiment.command("run")
@click.option("--id", "experiment_id", required=True, help="Experiment id")
def experiment_run(experiment_id):
    """Run an experiment and persist the report."""
    from spooling.experiments import run_experiment, load_run
    console.print(f"[bold]Running experiment {experiment_id}...[/bold]")
    try:
        run_id = run_experiment(experiment_id)
    except Exception as e:
        console.print(f"[red]Run failed:[/red] {e}")
        raise SystemExit(1)
    run = load_run(run_id)
    console.print(f"[green]Run complete: {run_id}[/green]")
    if run and run.get("overall_scores"):
        console.print("Scores:")
        for name, score in run["overall_scores"].items():
            console.print(f"  - {name}: {score}")


@experiment.command("inspect")
@click.option("--id", "experiment_id", required=True, help="Experiment id")
def experiment_inspect(experiment_id):
    """Show the spec/definition of an experiment."""
    from spooling.experiments import load_experiment
    import json as _json

    spec = load_experiment(experiment_id)
    if not spec:
        console.print(f"[red]Experiment not found: {experiment_id}[/red]")
        return

    console.print(Panel(
        f"ID:          [bold]{spec.id}[/bold]\n"
        f"Name:        {spec.name}\n"
        f"Description: {spec.description or '—'}\n"
        f"Cases:       {len(spec.cases)}\n"
        f"Evaluators:  {len(spec.evaluators)}",
        title="[bold]Experiment Spec[/bold]",
        style="cyan",
    ))

    if spec.cases:
        table = Table(title="Cases", show_lines=True)
        table.add_column("#", justify="right")
        table.add_column("Input")
        table.add_column("Expected", style="dim")
        for i, c in enumerate(spec.cases, 1):
            inp = _json.dumps(c.get("input", ""))[:80] if isinstance(c.get("input"), dict) else str(c.get("input", ""))[:80]
            exp = str(c.get("expected_output", ""))[:60]
            table.add_row(str(i), inp, exp)
        console.print(table)

    if spec.evaluators:
        table = Table(title="Evaluators", show_lines=False)
        table.add_column("Name", style="cyan")
        table.add_column("Kind")
        for e in spec.evaluators:
            table.add_row(e.get("name", ""), e.get("kind", ""))
        console.print(table)


@experiment.command("runs")
@click.option("--id", "experiment_id", default=None, help="Filter to a specific experiment id")
@click.option("--limit", "-n", default=20, help="Max runs to show (default: 20)")
def experiment_runs(experiment_id, limit):
    """List past experiment run history."""
    from spooling.experiments import list_runs
    import json as _json

    rows = list_runs(experiment_id=experiment_id, limit=limit)
    if not rows:
        console.print("[yellow]No runs found.[/yellow]")
        return

    table = Table(title="Experiment Runs", show_lines=False)
    table.add_column("Run ID", style="cyan")
    table.add_column("Experiment")
    table.add_column("Status")
    table.add_column("Started", style="dim")
    table.add_column("Finished", style="dim")
    table.add_column("Scores")

    for r in rows:
        scores = r.get("overall_scores") or {}
        if isinstance(scores, str):
            try:
                scores = _json.loads(scores)
            except Exception:
                scores = {}
        score_str = "  ".join(f"{k}: {v:.2f}" if isinstance(v, float) else f"{k}: {v}" for k, v in scores.items())
        status_color = "green" if r["status"] == "completed" else "red" if r["status"] == "failed" else "yellow"
        table.add_row(
            (r["id"] or "")[:16],
            (r["experiment_id"] or "")[:20],
            f"[{status_color}]{r['status']}[/{status_color}]",
            str(r.get("started_at") or "")[:19],
            str(r.get("finished_at") or "")[:19],
            score_str or "—",
        )
    console.print(table)


@experiment.command("show")
@click.option("--run", "run_id", required=True, help="Run id")
def experiment_show(run_id):
    """Show the report for a past run."""
    from spooling.experiments import load_run
    run = load_run(run_id)
    if not run:
        console.print(f"[red]Run not found: {run_id}[/red]")
        return
    console.print(f"[bold]Run {run_id}[/bold] ({run['status']})")
    console.print(f"Experiment: {run['experiment_id']}")
    console.print(f"Started:    {run['started_at']}")
    console.print(f"Finished:   {run['finished_at']}")
    if run.get("error"):
        console.print(f"[red]Error:[/red] {run['error']}")
    if run.get("overall_scores"):
        table = Table(title="Overall scores")
        table.add_column("Evaluator", style="cyan")
        table.add_column("Score", justify="right")
        for k, v in run["overall_scores"].items():
            table.add_row(k, f"{v:.3f}" if isinstance(v, (int, float)) else str(v))
        console.print(table)


@cli.group()
def cost():
    """Show cost details and track spending in $."""
    pass


@cost.command("overview")
@click.option("--provider", "-p", default=None, help="Filter by provider id")
@click.option("--days", type=int, default=None, help="Only look at the last N days")
def cost_overview(provider, days):
    """Aggregate cost broken down by input/output/cache."""
    from spooling.stats import get_cost_summary

    c = get_cost_summary(provider=provider, days=days)
    total_tokens = c["input_tokens"] + c["output_tokens"]

    console.print(Panel(
        f"Total cost:  [bold]${c['cost_usd']:.2f}[/bold]\n"
        f"Input tokens:  {c['input_tokens']:,}\n"
        f"Output tokens: {c['output_tokens']:,}\n"
        f"Cache read:    {c['cache_read_tokens']:,}\n"
        f"Cache write:   {c['cache_write_tokens']:,}\n"
        f"Total tokens:  [bold]{total_tokens:,}[/bold]",
        title="[bold]Cost Overview[/bold]",
        style="green",
    ))


@cost.command("breakdown")
@click.option("--days", type=int, default=None, help="Only look at the last N days")
@click.option("--by", "group_by", type=click.Choice(["provider", "model", "project"]),
              default="provider", help="Breakdown dimension")
def cost_breakdown(days, group_by):
    """Cost broken down by provider, model, or project."""
    from spooling.stats import get_cost_by_provider, get_cost_by_model, get_cost_by_project

    lookup = {
        "provider": (get_cost_by_provider, "Provider"),
        "model": (get_cost_by_model, "Model"),
        "project": (get_cost_by_project, "Project"),
    }
    fn, label = lookup[group_by]
    rows = fn(days=days)

    if not rows:
        console.print("[yellow]No cost data found.[/yellow]")
        return

    table = Table(title=f"Cost by {label}", show_lines=False)
    table.add_column(label, style="cyan")
    table.add_column("Sessions", justify="right")
    table.add_column("In Tokens", justify="right")
    table.add_column("Out Tokens", justify="right")
    table.add_column("Cache R", justify="right")
    table.add_column("Cache W", justify="right")
    table.add_column("Cost", justify="right")

    for r in rows:
        name = r.get("provider_id") or r.get("model") or r.get("project") or "unknown"
        if group_by == "project":
            name = _clean_project(name)
        table.add_row(
            str(name)[:40],
            str(r.get("sessions", r.get("traces", r.get("calls", 0)))),
            f"{int(r.get('input_tokens', 0)):,}",
            f"{int(r.get('output_tokens', 0)):,}",
            f"{int(r.get('cache_read_tokens', 0)):,}",
            f"{int(r.get('cache_write_tokens', 0)):,}",
            f"${float(r.get('cost', 0)):.2f}",
        )
    console.print(table)


@cost.command("daily")
@click.option("--days", default=30, help="Number of days to show")
@click.option("--provider", "-p", default=None, help="Filter by provider id")
def cost_daily(days, provider):
    """Daily cost trend."""
    from spooling.stats import get_daily_stats
    rows = get_daily_stats(days=days, provider=provider)

    if not rows:
        console.print("[yellow]No daily cost data.[/yellow]")
        return

    table = Table(title=f"Daily Cost (last {days} days)", show_lines=False)
    table.add_column("Date", style="cyan")
    table.add_column("Sessions", justify="right")
    table.add_column("Tokens", justify="right")
    table.add_column("Cost", justify="right")

    for r in rows:
        table.add_row(
            str(r["day"]),
            str(r["sessions"]),
            f"{int(r.get('total_tokens', 0)):,}",
            f"${float(r['cost']):.2f}",
        )
    console.print(table)


@cost.command("monthly")
@click.option("--months", default=12, help="Number of months to show")
def cost_monthly(months):
    """Monthly cost trend."""
    from spooling.stats import get_monthly_cost
    rows = get_monthly_cost(months=months)

    if not rows:
        console.print("[yellow]No monthly cost data.[/yellow]")
        return

    table = Table(title=f"Monthly Cost (last {months} months)", show_lines=False)
    table.add_column("Month", style="cyan")
    table.add_column("Sessions", justify="right")
    table.add_column("Tokens", justify="right")
    table.add_column("Cost", justify="right")

    for r in rows:
        month_str = r["month"].strftime("%Y-%m") if r["month"] else "unknown"
        table.add_row(
            month_str,
            str(r["sessions"]),
            f"{int(r.get('total_tokens', 0)):,}",
            f"${float(r['cost']):.2f}",
        )
    console.print(table)


@cost.command("session")
@click.argument("session_id")
def cost_session(session_id):
    """Detailed cost breakdown for a single session."""
    from spooling.stats import get_session_cost_detail

    detail = get_session_cost_detail(session_id)
    if not detail:
        console.print(f"[yellow]Session not found: {session_id}[/yellow]")
        return

    title = detail["title"] or "(no title)"
    console.print(Panel(
        f"Session:     [bold]{detail['session_id'][:12]}...[/bold]\n"
        f"Provider:    {detail['provider_id']}\n"
        f"Project:     {detail['project'] or '—'}\n"
        f"Model:       {detail['model'] or '—'}\n"
        f"Messages:    {detail['message_count']}\n"
        f"Tool calls:  {detail['tool_call_count']}\n"
        f"Input tokens:  {detail['tokens']['input']:,}\n"
        f"Output tokens: {detail['tokens']['output']:,}\n"
        f"Cache read:    {detail['tokens']['cache_read']:,}\n"
        f"Cache write:   {detail['tokens']['cache_write']:,}\n"
        f"Cost:        [bold]${detail['cost_usd']:.4f}[/bold]",
        title=f"[bold]Session Cost[/bold] — {title[:60]}",
        style="green",
    ))

    if detail["per_model"]:
        table = Table(title="Per-model cost breakdown", show_lines=False)
        table.add_column("Model", style="cyan")
        table.add_column("Cost", justify="right")
        for model_name, model_cost in sorted(detail["per_model"].items(),
                                              key=lambda x: x[1], reverse=True):
            table.add_row(model_name, f"${model_cost:.4f}")
        console.print(table)

    if detail["llm_calls"]:
        table = Table(title="LLM call details", show_lines=False)
        table.add_column("#", justify="right")
        table.add_column("Model")
        table.add_column("In", justify="right")
        table.add_column("Out", justify="right")
        table.add_column("CR", justify="right")
        table.add_column("CW", justify="right")
        table.add_column("Cost", justify="right")
        for i, sp in enumerate(detail["llm_calls"], 1):
            table.add_row(
                str(i),
                sp["model"] or "—",
                str(sp["input_tokens"]),
                str(sp["output_tokens"]),
                str(sp["cache_read_tokens"]),
                str(sp["cache_write_tokens"]),
                f"${float(sp['cost_usd'] or 0):.4f}",
            )
        console.print(table)


@cost.command("subscription")
@click.option("--provider", "-p", required=True,
              help=f"Provider id (e.g. cursor, copilot, windsurf, codex, gemini, kiro)")
@click.option("--days", default=30, type=int, help="Look-back window in days (default: 30)")
def cost_subscription(provider, days):
    """Estimate flat-rate subscription spend for a provider.

    Uses your actual model usage to infer which plan tier you were on,
    then calculates the subscription cost over the date range — which is
    typically far lower than the API-equivalent token cost shown by
    'spooling cost overview'.

    \b
    Examples:
      spooling cost subscription --provider cursor
      spooling cost subscription --provider copilot --days 90
    """
    from spooling.subscription_pricing import subscription_cost_for_range
    from spooling.db import get_connection
    from datetime import datetime as _dt, timezone, timedelta

    conn = get_connection()
    cutoff = (_dt.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT model, MIN(started_at) AS first, MAX(ended_at) AS last
           FROM sessions
           WHERE provider_id = ? AND started_at >= ?
           GROUP BY model""",
        (provider, cutoff),
    ).fetchall()
    conn.close()

    if not rows:
        console.print(f"[yellow]No sessions found for provider '{provider}' in the last {days} days.[/yellow]")
        return

    models_used = [r["model"] for r in rows]
    # date range across all sessions
    all_starts = [r["first"] for r in rows if r["first"]]
    all_ends   = [r["last"]  for r in rows if r["last"]]

    def _parse(ts):
        if not ts:
            return None
        if isinstance(ts, _dt):
            return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts
        try:
            return _dt.fromisoformat(ts).replace(tzinfo=timezone.utc)
        except Exception:
            return None

    started_at = min((_parse(t) for t in all_starts if _parse(t)), default=None)
    ended_at   = max((_parse(t) for t in all_ends   if _parse(t)), default=None) or _dt.now(timezone.utc)

    result = subscription_cost_for_range(provider, models_used, started_at, ended_at)

    console.print(Panel(
        f"Provider:      [bold]{provider}[/bold]\n"
        f"Plan tier:     [bold]{result['plan']}[/bold]\n"
        f"Monthly cost:  ${result['monthly_usd']:.2f}/mo\n"
        f"Months billed: {result['months']}\n"
        f"Est. total:    [bold]${result['cost_usd']:.2f}[/bold]\n"
        f"\n[dim]Models detected: {', '.join(m for m in set(models_used) if m) or '—'}[/dim]",
        title="[bold]Subscription Cost Estimate[/bold]",
        style="green",
    ))


@cost.command("recalc")
@click.option("--session", "session_id", default=None, help="Single session id to recalc")
@click.option("--provider", "-p", default=None, help="Recalc all sessions for a provider")
@click.option("--apply", "do_apply", is_flag=True, default=False,
              help="Actually update rows (default is dry-run)")
def cost_recalc(session_id, provider, do_apply):
    """Re-price sessions/traces against the current LiteLLM rate table.

    Defaults to dry-run (no writes). Pass --apply to persist changes.
    """
    from spooling.stats import recalc_cost
    result = recalc_cost(session_id=session_id, provider=provider, dry_run=not do_apply)

    if do_apply:
        console.print(f"[green]Applied[/green] — {result['sessions_changed']} sessions + "
                      f"{result['traces_changed']} traces updated.")
    else:
        console.print(f"[yellow]Dry-run[/yellow] — pass [bold]--apply[/bold] to persist changes.")

    console.print(Panel(
        f"Sessions reviewed: {result['sessions_reviewed']}\n"
        f"Traces reviewed:   {result['traces_reviewed']}\n"
        f"Sessions changed:  {result['sessions_changed']}\n"
        f"Traces changed:    {result['traces_changed']}\n"
        f"Total old cost:    ${result['total_old_cost']:.4f}\n"
        f"Total new cost:    ${result['total_new_cost']:.4f}\n"
        f"Difference:        [bold]${result['total_diff']:.4f}[/bold]",
        title="[bold]Recalc Summary[/bold]",
        style="green" if abs(result['total_diff']) < 0.01 else "yellow",
    ))

    if result["changes"]:
        table = Table(title="Changes (first 50)", show_lines=False)
        table.add_column("Session", style="cyan")
        table.add_column("Old $", justify="right")
        table.add_column("New $", justify="right")
        table.add_column("Diff", justify="right")
        for ch in result["changes"][:50]:
            sid = (ch.get("session_id") or "")[:12]
            table.add_row(
                sid,
                f"${ch['old_cost']:.4f}",
                f"${ch['new_cost']:.4f}",
                f"[{'green' if ch['diff'] >= 0 else 'red'}]{ch['diff']:+.4f}[/{'green' if ch['diff'] >= 0 else 'red'}]",
            )
        console.print(table)


@cli.group()
def pricing():
    """Manage the LiteLLM-backed model pricing table."""
    pass


@pricing.command("refresh")
def pricing_refresh():
    """Force-fetch the LiteLLM model pricing table into ~/.spool/model_prices.json."""
    from spooling import pricing as _pricing
    try:
        data = _pricing.refresh()
        console.print(f"[green]Pricing refreshed:[/green] {len(data)} models cached at {_pricing.CACHE_FILE}")
    except Exception as e:
        console.print(f"[red]Pricing refresh failed:[/red] {e}")
        raise SystemExit(1)


@pricing.command("show")
@click.argument("model", required=False)
def pricing_show(model):
    """Show the cached pricing for one model, or the source status if no model given."""
    from spooling import pricing as _pricing

    if not model:
        status = _pricing.table_status()
        table = Table(title="Pricing source")
        table.add_column("Key", style="cyan")
        table.add_column("Value")
        for k, v in status.items():
            table.add_row(k, str(v))
        console.print(table)
        return

    rates = _pricing.get_rates(model)
    table = Table(title=f"Rates for {model}")
    table.add_column("Component", style="cyan")
    table.add_column("$/Mtok", justify="right")
    for label, rate in [
        ("Input", rates.input),
        ("Output", rates.output),
        ("Cache write", rates.cache_write),
        ("Cache read", rates.cache_read),
    ]:
        table.add_row(label, f"${rate * 1_000_000:.2f}")
    console.print(table)


@cli.command()
@click.option("--port", "-p", default=3004, type=int, help="Local port to tunnel (default: 3004 for Spooling MCP)")
@click.option("--name", "-n", default=None, help="Name for this tunnel (for display)")
def tunnel(port, name):
    """Start a Cloudflare tunnel to expose a local MCP server.

    Creates a quick tunnel (no account required) that exposes your local MCP
    server to the internet. The tunnel URL can be used by any
    MCP-compatible client on any device.

    If a tunnel token has been generated (via [bold]spooling token generate[/bold]),
    the printed config snippet includes the Bearer auth header automatically.

    Examples:
    \b
    spooling tunnel                    # Tunnel Spooling MCP (port 3004)
    spooling tunnel --port 8090        # Tunnel a custom MCP server
    """
    import json as _json
    from spooling.tunnel import start_tunnel
    from spooling.tunnel_auth import load_token

    tok = load_token()

    if tok:
        console.print()
        console.print(f"[bold cyan]Tunnel token:[/bold cyan] [bold]{tok}[/bold]")
        console.print("[dim]The MCP server will require this token on every request.[/dim]")
        console.print()
    else:
        console.print()
        console.print("[yellow]No tunnel token configured — the endpoint will be unauthenticated.[/yellow]")
        console.print("[dim]Run [bold]spooling token generate[/bold] then restart [bold]spooling mcp[/bold] to secure it.[/dim]")
        console.print()

    display_name = name or f"port {port}"
    console.print(f"[bold]Starting tunnel for {display_name}...[/bold]")

    def _on_ready(url: str) -> None:
        mcp_server_config: dict = {"type": "http", "url": f"{url}/mcp"}
        if tok:
            console.print("[bold cyan]Tunnel auth header (required):[/bold cyan]")
            console.print(f"  Authorization: Bearer {tok}")
            console.print("[dim]Restart `spooling mcp` if it was started before token generation/rotation. This token is separate from your Spooling Cloud API key.[/dim]")
            console.print()
            mcp_server_config["headers"] = {"Authorization": f"Bearer {tok}"}
        else:
            console.print("[yellow]No tunnel token configured — the endpoint will be unauthenticated.[/yellow]")
            console.print("[dim]Run `spooling token generate`, restart `spooling mcp`, then rerun tunnel to secure it.[/dim]")
            console.print()
        snippet = _json.dumps({"mcpServers": {"spooling": mcp_server_config}}, indent=2)
        console.print("[dim]Add this to your MCP client config:[/dim]")
        console.print(f"[bold]{snippet}[/bold]")
        console.print()

    start_tunnel(port=port, name=name, on_ready=_on_ready)


@cli.command()
@click.option("--stdio", is_flag=True, help="Use stdio transport (default is streamable-HTTP)")
@click.option("--local", "local_mode", flag_value="local", default=True, help="Local DB only, no cloud fallback")
@click.option("--cloud", "local_mode", flag_value="cloud", help="Cloud only, skip local DB")
@click.option("--hybrid", "local_mode", flag_value="hybrid", help="Local DB with cloud fallback (default)")
def mcp(stdio, local_mode):
    """Launch the Spooling MCP server.

    Defaults to streamable-HTTP at http://127.0.0.1:3004/mcp so any
    MCP-compatible agent (Codex, Cursor, web agents) can
    connect by URL. Pass --stdio for stdio-only clients.

    Data source modes:
    \b
    --hybrid   Local DB with cloud fallback (default)
    --local    Local DB only
    --cloud    Cloud only
    """
    from spooling.mcp_server import set_mode, serve_http as _serve_http, serve_stdio as _serve_stdio, MCP_URL
    set_mode(local_mode or "hybrid")
    if stdio:
        console.print("[bold]Spooling MCP[/bold] over stdio")
        _serve_stdio()
    else:
        console.print(f"[bold]Spooling MCP[/bold] at {MCP_URL}")
        _serve_http()


def _check_ollama_preflight() -> None:
    """Ping Ollama at the configured URL and warn if it's down.

    Non-blocking: Spooling still starts because the user may have switched
    the chat agent to Anthropic, and LLM-judge evals are opt-in. The
    warning makes it obvious why evals/chat would fail with "All
    connection attempts failed" otherwise.
    """
    import urllib.request
    import urllib.error

    ollama_url = "http://localhost:11434"
    try:
        from spooling.db import get_connection
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT config FROM providers WHERE id = 'spooling-agent'"
            ).fetchone()
        finally:
            conn.close()
        cfg = (row["config"] if row and isinstance(row.get("config"), dict) else {}) if row else {}
        ollama_url = cfg.get("ollama_url") or ollama_url
    except Exception:
        pass

    try:
        urllib.request.urlopen(f"{ollama_url}/api/tags", timeout=1.5).read()
    except (urllib.error.URLError, TimeoutError, OSError):
        console.print(
            f"[yellow]  ! Ollama is not reachable at {ollama_url}.[/yellow]"
        )
        console.print(
            "[dim]    Chat and LLM-judge evals will fail until you run:[/dim] "
            "[bold]ollama serve[/bold]"
        )


from spooling.cloud import cloud as _cloud_group, push as _push_cmd
cli.add_command(_cloud_group)
cli.add_command(_push_cmd)


# ---------------------------------------------------------------------------
# Redact
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--file", "path", default=None, type=click.Path(exists=True), help="File to scan for secrets")
@click.option("--session", "session_id", default=None, help="Scan a specific session's messages from the local DB")
@click.option("--show", is_flag=True, help="Print the redacted text (default: summary only)")
def redact(path, session_id, show):
    """Scan text or a session for secrets that would be redacted on push.

    Useful for auditing what the pre-push redactor would catch before
    running 'spooling push'.

    \b
    Examples:
      spooling redact --file ./notes.txt
      spooling redact --session <session_id>
      spooling redact --file ./notes.txt --show
    """
    from spooling.redact import redact_text

    if not path and not session_id:
        console.print("[red]Provide --file or --session.[/red]")
        raise SystemExit(1)

    if path:
        with open(path) as f:
            text = f.read()
        source = path
    else:
        from spooling.db import get_connection
        conn = get_connection()
        rows = conn.execute(
            "SELECT role, content FROM messages WHERE session_id = ? ORDER BY timestamp",
            (session_id,),
        ).fetchall()
        conn.close()
        if not rows:
            console.print(f"[yellow]No messages found for session {session_id}[/yellow]")
            return
        text = "\n".join(f"[{r['role']}] {r['content'] or ''}" for r in rows)
        source = f"session {session_id[:12]}..."

    redacted, hits = redact_text(text)

    if not hits:
        console.print(f"[green]No secrets detected in {source}.[/green]")
    else:
        console.print(f"[yellow]{len(hits)} secret(s) detected in {source}:[/yellow]")
        table = Table(show_lines=False)
        table.add_column("Label", style="red")
        table.add_column("Position", style="dim")
        for h in hits:
            table.add_row(h.label, f"chars {h.span[0]}–{h.span[1]}")
        console.print(table)

    if show:
        console.print("\n[bold]Redacted text:[/bold]")
        console.print(redacted[:4000] + ("[dim]... truncated[/dim]" if len(redacted) > 4000 else ""))


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

class _SessionGroup(click.Group):
    """`spooling session <id>` is shorthand for `spooling session show <id>`."""

    def resolve_command(self, ctx, args):
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            if args and not args[0].startswith("-") and "show" in self.commands:
                return "show", self.commands["show"], args
            raise


@cli.group(cls=_SessionGroup)
def session():
    """Inspect and list local sessions.

    \b
    spooling session list                  list sessions with ids
    spooling session show ID -m            read a session's full text
    spooling session ID -m                 same as 'show ID'
    """
    pass


@session.command("list")
@click.option("--project", "-p", default=None, help="Filter by exact project name")
@click.option("--cwd", default=None, help="Filter by cwd substring")
@click.option("--title", default=None, help="Filter by title substring")
@click.option("--id", "id_part", default=None, help="Filter by session id substring")
@click.option("--summaries", "-s", is_flag=True, help="Show each session's summary instead of its title (falls back to the title)")
@click.option("--limit", "-n", default=20, help="Max sessions to return (default: 20)")
def session_list(project, cwd, title, id_part, limit, summaries):
    """List local sessions with optional filters."""
    from spooling.db import get_connection
    from datetime import datetime as _dt

    conn = get_connection()
    wheres = []
    params: list = []
    if project:
        wheres.append("LOWER(project) = LOWER(?)")
        params.append(project)
    if cwd:
        wheres.append("cwd LIKE ?")
        params.append(f"%{cwd}%")
    if title:
        wheres.append("title LIKE ?")
        params.append(f"%{title}%")
    if id_part:
        wheres.append("id LIKE ?")
        params.append(f"%{id_part}%")
    where_clause = ("WHERE " + " AND ".join(wheres)) if wheres else ""
    params.append(limit)

    rows = conn.execute(
        f"""SELECT id, provider_id, project, title, started_at,
                   summary,
                   message_count, tool_call_count, estimated_cost_usd
            FROM sessions {where_clause}
            ORDER BY started_at DESC NULLS LAST LIMIT ?""",
        tuple(params),
    ).fetchall()
    conn.close()

    if not rows:
        console.print("[yellow]No sessions found.[/yellow]")
        return

    table = Table(title=f"Sessions ({len(rows)})", show_lines=False)
    table.add_column("Session ID", style="cyan", no_wrap=True)
    table.add_column("Provider")
    table.add_column("Project")
    table.add_column("Summary" if summaries else "Title")
    table.add_column("Started", style="dim")
    table.add_column("Msgs", justify="right")
    table.add_column("Tools", justify="right")
    table.add_column("Cost", justify="right")

    for r in rows:
        raw_ts = r["started_at"]
        if raw_ts and isinstance(raw_ts, str):
            try:
                raw_ts = _dt.fromisoformat(raw_ts)
            except ValueError:
                raw_ts = None
        ts = raw_ts.strftime("%m/%d %H:%M") if raw_ts else ""
        table.add_row(
            r["id"] or "",
            r["provider_id"] or "",
            _clean_project(r["project"] or ""),
            ((r["summary"] or r["title"] or "")[:90] if summaries else (r["title"] or "")[:45]),
            ts,
            str(r["message_count"] or 0),
            str(r["tool_call_count"] or 0),
            f"${float(r['estimated_cost_usd'] or 0):.4f}",
        )
    console.print(table)


@session.command("show")
@click.argument("session_id")
@click.option("--messages", "-m", is_flag=True, help="Print the full session text (all messages)")
@click.option("--max-chars", default=0, type=int, help="Truncate each message to N chars (0 = no limit)")
def session_show(session_id, messages, max_chars):
    """Show a session by id (full id or unique prefix), optionally with its full text."""
    from spooling.stats import get_session_detail
    from spooling.sessions import resolve_session_ids

    matches = resolve_session_ids(session_id)
    if len(matches) > 1:
        console.print(f"[yellow]'{session_id}' is ambiguous; matches:[/yellow]")
        for m in matches:
            console.print(f"  {m}")
        raise SystemExit(1)
    if matches:
        session_id = matches[0]

    detail = get_session_detail(session_id)
    if not detail:
        console.print(
            f"[yellow]Session not found: {session_id}[/yellow]\n"
            "[dim]Find ids with 'spooling session list --id PART' or 'spooling search QUERY'. "
            "If the session is recent, run 'spooling sync' first.[/dim]"
        )
        raise SystemExit(1)

    s = detail["session"]
    console.print(Panel(
        f"ID:          [bold]{s['id']}[/bold]\n"
        f"Provider:    {s.get('provider_id') or '—'}\n"
        f"Project:     {_clean_project(s.get('project') or '—')}\n"
        f"Model:       {s.get('model') or '—'}\n"
        f"Started:     {str(s.get('started_at') or '')[:19]}\n"
        f"Ended:       {str(s.get('ended_at') or '')[:19]}\n"
        f"Messages:    {s.get('message_count', 0)}\n"
        f"Tool calls:  {s.get('tool_call_count', 0)}\n"
        f"In tokens:   {s.get('estimated_input_tokens', 0):,}\n"
        f"Out tokens:  {s.get('estimated_output_tokens', 0):,}\n"
        f"Cost:        [bold]${float(s.get('estimated_cost_usd') or 0):.4f}[/bold]",
        title=f"[bold]{(s.get('title') or 'Session')[:60]}[/bold]",
        style="blue",
    ))

    if s.get("summary"):
        console.print("[bold]Summary[/bold]")
        console.print(s["summary"], markup=False, highlight=False)
        generated_at = s.get("summary_message_count")
        if generated_at is not None and (s.get("message_count") or 0) > generated_at:
            console.print(
                f"(session has grown since this was written; refresh with "
                f"'spooling summarize {s['id']}')",
                style="dim", markup=False, highlight=False,
            )
        console.print()

    if detail["tool_summary"]:
        table = Table(title="Tool Usage", show_lines=False)
        table.add_column("Tool", style="magenta")
        table.add_column("Uses", justify="right")
        for t in detail["tool_summary"]:
            table.add_row(t["tool_name"], str(t["uses"]))
        console.print(table)

    if messages and detail["messages"]:
        for m in detail["messages"]:
            role = m.get("role") or ""
            color = "green" if role == "user" else "blue"
            console.print(f"\n[{color}]{role}[/{color}] [dim]{str(m.get('timestamp') or '')[:19]}[/dim]")
            content = m.get("content") or ""
            if max_chars and len(content) > max_chars:
                content = content[:max_chars] + "..."
            console.print(content, markup=False, highlight=False)
            if m.get("tool_calls"):
                tools = ", ".join(tc["name"] for tc in m["tool_calls"])
                console.print(f"Tools: {tools}", style="dim", markup=False)
    elif not messages and detail["messages"]:
        console.print(f"[dim]{len(detail['messages'])} messages — pass --messages to print the session text[/dim]")


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("session_ids", nargs=-1)
@click.option("--project", "-p", default=None, help="Only sessions in this exact project")
@click.option("--provider", default=None, help="Only sessions from this provider id")
@click.option("--days", "-d", default=None, type=int, help="Only sessions started in the last N days")
@click.option("--limit", "-n", default=20, show_default=True, help="Max sessions to summarize")
@click.option("--min-messages", default=4, show_default=True,
              help="Skip sessions shorter than this (ignored when ids are given)")
@click.option("--backend", type=click.Choice(["openai", "anthropic", "bedrock", "claude-code", "opencode"]), default=None,
              help="LLM backend (default: $SPOOLING_SUMMARY_BACKEND or openai = any OpenAI-compatible endpoint, e.g. local Ollama)")
@click.option("--model", default=None, help="Model name or id (default: $SPOOLING_SUMMARY_MODEL, else qwen2.5:7b for openai, claude-haiku-4-5 for anthropic; required for bedrock)")
@click.option("--region", default=None, help="AWS region for --backend bedrock (default: $AWS_REGION)")
@click.option("--ssh", default=None, metavar="HOST",
              help="Run --backend claude-code or opencode on this SSH host (e.g. another Mac where it is signed in)")
@click.option("--cli-cmd", default=None,
              help="Command for claude-code / opencode if it isn't on PATH (e.g. ~/.local/bin/claude); runs on --ssh HOST if set")
@click.option("--base-url", default=None,
              help="Endpoint for --backend openai (default: $SPOOLING_SUMMARY_BASE_URL or local Ollama)")
@click.option("--force", is_flag=True, help="Regenerate even if a summary exists (replaces provider summaries too)")
@click.option("--dry-run", is_flag=True, help="List what would be summarized; call no model")
@click.option("--yes", "-y", is_flag=True, help="Don't ask before sending text to a non-local endpoint")
def summarize(session_ids, project, provider, days, limit, min_messages, backend, model, region, ssh, cli_cmd, base_url, force, dry_run, yes):
    """Generate short summaries for sessions that don't have one.

    Uses a model you configure; the default is a local Ollama daemon, so
    nothing leaves your machine. Transcripts are secret-redacted before they
    are sent. Sessions whose summary came from the provider are left alone
    unless --force is given; summaries we generated are refreshed when the
    session has grown since.

    \b
    Examples:
      spooling summarize --dry-run
      spooling summarize -n 10 --days 7
      spooling summarize ses_e6310bd1 --force
      spooling summarize --base-url https://api.openai.com/v1 --model gpt-4o-mini
      spooling summarize --backend anthropic
      spooling summarize --backend claude-code            # reuse your Claude Code login
      spooling summarize --backend claude-code --ssh my-other-mac
      spooling summarize --backend opencode --model amazon-bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
      spooling summarize --backend bedrock --model us.anthropic.claude-haiku-4-5-20251001-v1:0
    """
    from spooling.db import get_connection
    from spooling import summarize as sm
    from spooling.sessions import resolve_session_ids

    backend = backend or sm.DEFAULT_BACKEND
    if backend not in sm.BACKENDS:
        console.print(f"[red]Unknown backend {backend!r}; choose from {', '.join(sm.BACKENDS)}.[/red]")
        raise SystemExit(1)
    base_url = base_url or sm.DEFAULT_BASE_URL
    try:
        model = sm.resolve_model(backend, model)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise SystemExit(1)
    if (ssh or cli_cmd) and backend not in sm.CLI_BACKENDS:
        console.print("[red]--ssh and --cli-cmd only apply to --backend claude-code or opencode.[/red]")
        raise SystemExit(1)
    if backend == "openai":
        where = base_url
    elif backend in sm.CLI_BACKENDS:
        where = backend + (f" on {ssh}" if ssh else "")
    else:
        where = backend + (f" ({region})" if region else "")

    resolved: list[str] = []
    for ref in session_ids:
        matches = resolve_session_ids(ref)
        if not matches:
            console.print(f"[red]Session not found:[/red] {ref}")
            raise SystemExit(1)
        if len(matches) > 1:
            console.print(f"[yellow]'{ref}' is ambiguous; matches:[/yellow]")
            for m in matches:
                console.print(f"  {m}")
            raise SystemExit(1)
        resolved.append(matches[0])

    conn = get_connection()
    try:
        targets = sm.select_sessions(
            conn, session_ids=resolved or None, project=project, provider=provider,
            days=days, min_messages=min_messages, force=force, limit=limit,
        )
        if not targets:
            console.print("[green]Nothing to summarize.[/green]")
            if resolved and not force:
                console.print("[dim]Named sessions that already have a summary need --force.[/dim]")
            return

        if dry_run:
            table = Table(title=f"Would summarize {len(targets)} session(s)", show_lines=False)
            table.add_column("Session ID", style="cyan", no_wrap=True)
            table.add_column("Project")
            table.add_column("Msgs", justify="right")
            table.add_column("Title")
            table.add_column("Existing summary", style="dim")
            for t in targets:
                table.add_row(
                    t["id"], _clean_project(t["project"] or ""), str(t["message_count"] or 0),
                    (t["title"] or "")[:40], "yes" if t["summary"] else "",
                )
            console.print(table)
            console.print(f"[dim]Model: {model} via {where}[/dim]")
            return

        if not sm.is_local_backend(backend, base_url) and not yes:
            console.print(
                f"[yellow]{where} is not local.[/yellow] Redacted transcripts of "
                f"{len(targets)} session(s) will be sent to it."
            )
            if not click.confirm("Continue?", default=False):
                raise SystemExit(1)

        ok = failed = 0
        for t in targets:
            label = f"{t['id'][:16]}  {(t['title'] or '')[:40]}"
            transcript = sm.build_transcript(conn, t["id"])
            if not transcript:
                console.print(f"[dim]skip[/dim]  {label} (no message text)")
                continue
            if transcript.startswith(f"[user] {sm.RUN_MARKER}"):
                console.print(f"[dim]skip[/dim]  {label} (a summarizer run, not real work)")
                continue
            try:
                text = sm.generate_summary(
                    transcript, model=model, base_url=base_url, backend=backend, region=region,
                    ssh=ssh, cli_cmd=cli_cmd,
                )
            except Exception as e:
                failed += 1
                from rich.markup import escape
                console.print(f"[red]fail[/red]  {escape(label)}: {escape(str(e))}", highlight=False)
                # Bad credentials or an unreachable server fail every session the same way.
                if sm.is_fatal_error(e):
                    console.print(f"[dim]Stopping: this will fail for every session. Check the endpoint, model and credentials for {escape(where)}.[/dim]")
                    break
                continue
            sm.store_summary(conn, t["id"], text, t["message_count"] or 0)
            ok += 1
            console.print(f"[green]ok[/green]    {label}")
            console.print(f"      {text}", markup=False, highlight=False, style="dim")
        console.print(f"\nSummarized {ok}, failed {failed}.")
        if failed and not ok:
            raise SystemExit(1)
    finally:
        conn.close()



# ---------------------------------------------------------------------------
# Stats providers subcommand
# ---------------------------------------------------------------------------

@cli.command("providers")
def stats_providers():
    """Show usage breakdown by provider."""
    from spooling.stats import get_provider_breakdown

    rows = get_provider_breakdown()
    if not rows:
        console.print("[yellow]No sessions synced yet. Run 'spooling sync' first.[/yellow]")
        return

    table = Table(title="Provider Breakdown", show_lines=False)
    table.add_column("Provider", style="cyan")
    table.add_column("Sessions", justify="right")
    table.add_column("Messages", justify="right")
    table.add_column("Tool Calls", justify="right")
    table.add_column("In Tokens", justify="right")
    table.add_column("Out Tokens", justify="right")
    table.add_column("Est. Cost", justify="right")
    table.add_column("Last Session", style="dim")

    for r in rows:
        last = str(r.get("last_session") or "")[:10]
        table.add_row(
            r["provider_id"] or "unknown",
            str(r["sessions"]),
            str(int(r["messages"] or 0)),
            str(int(r["tool_calls"] or 0)),
            f"{int(r['input_tokens'] or 0):,}",
            f"{int(r['output_tokens'] or 0):,}",
            f"${float(r['cost'] or 0):.2f}",
            last,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Tools / agents / traces insights
# ---------------------------------------------------------------------------

def _fmt_ms(ms) -> str:
    if ms is None:
        return "-"
    if ms < 1000:
        return f"{ms:.0f}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    return f"{ms / 60_000:.1f}m"


def _fmt_num(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.1f}K"
    return f"{n:,}"


def _emit_json(data) -> None:
    import json
    click.echo(json.dumps(data, indent=2, default=str))


def _reject_cloud_filters(**filters) -> None:
    used = [f"--{k}" for k, v in filters.items() if v]
    if used:
        raise click.UsageError(
            f"{', '.join(used)} can't be combined with --cloud "
            "(the cloud endpoint only supports --limit, --search and --mcp). "
            "Drop --cloud to filter local data."
        )


_FILTER_OPTS = [
    click.option("--days", type=int, default=None, help="Only the last N days"),
    click.option("--project", default=None, help="Project name contains this text"),
    click.option("--provider", "-p", default=None, help="Only this provider (claude-code, opencode, ...)"),
    click.option("--limit", "-n", type=int, default=20, show_default=True, help="Max rows"),
    click.option("--json", "as_json", is_flag=True, help="Print JSON instead of a table"),
]


def _filter_opts(fn):
    for opt in reversed(_FILTER_OPTS):
        fn = opt(fn)
    return fn


def _error_cell(n) -> str:
    return f"[red]{n}[/red]" if n else "0"


def _cloud_tool_rows(limit: int, search: str | None, mcps) -> list[dict]:
    """Cloud per-tool rows, filtered client-side by name/MCP server (server caps at 100)."""
    from spooling.cloud import cloud_tools
    from spooling.insights import mcp_server_of
    rows = cloud_tools(100)
    if search:
        rows = [r for r in rows if search.lower() in r["tool_name"].lower()]
    if mcps:
        rows = [r for r in rows
                if any(m.lower() in (mcp_server_of(r["tool_name"]) or "").lower() for m in mcps)]
    return rows[:limit]


@cli.command("tools")
@click.option("--agent", "agents", multiple=True, help="Only tools called by this agent (repeatable)")
@click.option("--mcp", "mcps", multiple=True, help="Only tools of MCP servers whose name contains this (repeatable)")
@click.option("--search", "-s", default=None, help="Only tools whose name contains this text")
@click.option("--cloud", "cloud_mode", is_flag=True, help="Use the cloud workspace instead of local data")
@_filter_opts
def tools_cmd(agents, mcps, search, cloud_mode, days, project, provider, limit, as_json):
    """Show which tools are used, how often, and how often they fail.

    MCP tools are named mcp__<server>__<tool>; use --mcp to see one server's tools.

    \b
    spooling tools                      top tools across all traces
    spooling tools -s read              tools whose name contains "read"
    spooling tools --mcp spool          tools from MCP servers matching "spool"
    spooling tools --agent explore      tools called by the 'explore' agent
    spooling tools --cloud --mcp github workspace-wide, from Spooling Cloud
    """
    if cloud_mode:
        _reject_cloud_filters(agent=agents, days=days, project=project, provider=provider)
        rows = _cloud_tool_rows(limit, search, mcps)
        if as_json:
            return _emit_json(rows)
        table = Table(title="Tools (cloud)", show_lines=False)
        table.add_column("Tool", style="cyan")
        table.add_column("Uses", justify="right")
        table.add_column("Sessions", justify="right")
        table.add_column("Errors", justify="right")
        for r in rows:
            table.add_row(r["tool_name"], _fmt_num(r["uses"]), _fmt_num(r["sessions"]), _error_cell(r["errors"]))
        console.print(table if rows else "[yellow]No matching tools in the cloud workspace.[/yellow]")
        return

    from spooling.insights import tool_stats
    rows = tool_stats(days=days, project=project, provider=provider, agents=list(agents) or None,
                      mcps=list(mcps) or None, search=search, limit=limit)
    if as_json:
        return _emit_json(rows)
    if not rows:
        console.print("[yellow]No matching tool data found. Run 'spooling sync' first"
                      + (" (agent filters need traces that contain agent spans)." if agents else ".") + "[/yellow]")
        return
    title = "Tools"
    if agents:
        title += f" called by {', '.join(agents)}"
    if mcps:
        title += f" from MCP {', '.join(mcps)}"
    table = Table(title=title, show_lines=False)
    table.add_column("Tool", style="cyan")
    table.add_column("Uses", justify="right")
    table.add_column("Traces", justify="right")
    table.add_column("Errors", justify="right")
    table.add_column("Avg time", justify="right", style="dim")
    for r in rows:
        table.add_row(r["name"], _fmt_num(r["uses"]), _fmt_num(r["traces"]),
                      _error_cell(r["errors"]), _fmt_ms(r["avg_ms"]))
    console.print(table)


@cli.command("mcps")
@click.argument("server", required=False)
@click.option("--search", "-s", default=None, help="Only servers/tools whose name contains this text")
@click.option("--cloud", "cloud_mode", is_flag=True, help="Use the cloud workspace instead of local data")
@_filter_opts
def mcps_cmd(server, search, cloud_mode, days, project, provider, limit, as_json):
    """Show which MCP servers were used, and which of their tools.

    With no argument, one row per MCP server. Pass a server name (or part of
    it) to list that server's tools instead.

    \b
    spooling mcps                       every MCP server used: tools, calls, traces, errors
    spooling mcps spool                 the tools of servers matching "spool"
    spooling mcps -s search             servers/tools with "search" in the name
    spooling mcps --days 7 --json
    spooling mcps --cloud               workspace-wide, from Spooling Cloud
    """
    if cloud_mode:
        _reject_cloud_filters(days=days, project=project, provider=provider)
        from spooling.insights import group_mcp_tools
        rows = _cloud_tool_rows(100, search, [server] if server else None)
        mcp_rows = [r for r in rows if r["tool_name"].lower().startswith("mcp__")]
        if server:
            mcp_rows = mcp_rows[:limit]
            if as_json:
                return _emit_json(mcp_rows)
            table = Table(title=f"MCP tools matching '{server}' (cloud)", show_lines=False)
            table.add_column("Tool", style="cyan")
            table.add_column("Uses", justify="right")
            table.add_column("Sessions", justify="right")
            table.add_column("Errors", justify="right")
            for r in mcp_rows:
                table.add_row(r["tool_name"], _fmt_num(r["uses"]), _fmt_num(r["sessions"]), _error_cell(r["errors"]))
            console.print(table if mcp_rows else "[yellow]No matching MCP tools in the cloud workspace.[/yellow]")
            return
        grouped = group_mcp_tools(mcp_rows)[:limit]
        if as_json:
            return _emit_json(grouped)
        table = Table(title="MCP servers (cloud)", show_lines=False)
        table.add_column("MCP server", style="cyan")
        table.add_column("Tools", justify="right")
        table.add_column("Calls", justify="right")
        table.add_column("Errors", justify="right")
        for g in grouped:
            table.add_row(g["name"], _fmt_num(g["tools"]), _fmt_num(g["calls"]), _error_cell(g["errors"]))
        console.print(table if grouped else "[yellow]No MCP tool calls in the cloud workspace.[/yellow]")
        console.print("[dim]Based on the 100 most-used tools in the workspace.[/dim]")
        return

    from spooling.insights import mcp_stats, tool_stats
    if server:
        rows = tool_stats(days=days, project=project, provider=provider, mcps=[server],
                          search=search, limit=limit)
        if as_json:
            return _emit_json(rows)
        if not rows:
            console.print(f"[yellow]No MCP tools found for a server matching '{server}'. "
                          "Run 'spooling mcps' to see the servers.[/yellow]")
            return
        table = Table(title=f"MCP tools matching '{server}'", show_lines=False)
        table.add_column("Tool", style="cyan")
        table.add_column("Server", style="dim")
        table.add_column("Uses", justify="right")
        table.add_column("Traces", justify="right")
        table.add_column("Errors", justify="right")
        table.add_column("Avg time", justify="right", style="dim")
        for r in rows:
            table.add_row(r["name"], r["mcp_server"] or "", _fmt_num(r["uses"]), _fmt_num(r["traces"]),
                          _error_cell(r["errors"]), _fmt_ms(r["avg_ms"]))
        console.print(table)
        return

    rows = mcp_stats(days=days, project=project, provider=provider, search=search, limit=limit)
    if as_json:
        return _emit_json(rows)
    if not rows:
        console.print(
            "[yellow]No MCP tool calls found.[/yellow]\n"
            "[dim]MCP tools are recorded as mcp__<server>__<tool>. Run 'spooling sync' after using one, "
            "or try 'spooling mcps --cloud'.[/dim]"
        )
        return
    table = Table(title="MCP servers", show_lines=False)
    table.add_column("MCP server", style="cyan")
    table.add_column("Tools", justify="right")
    table.add_column("Calls", justify="right")
    table.add_column("Traces", justify="right")
    table.add_column("Errors", justify="right")
    table.add_column("Avg time", justify="right", style="dim")
    for r in rows:
        table.add_row(r["name"], _fmt_num(r["tools"]), _fmt_num(r["calls"]), _fmt_num(r["traces"]),
                      _error_cell(r["errors"]), _fmt_ms(r["avg_ms"]))
    console.print(table)
    console.print("[dim]spooling mcps <server> lists a server's tools.[/dim]")


@cli.command("agents")
@click.option("--tool", "tools", multiple=True, help="Only agents that called this tool (repeatable)")
@click.option("--mcp", "mcps", multiple=True, help="Only agents that called a tool of an MCP server matching this (repeatable)")
@click.option("--search", "-s", default=None, help="Only agents whose name contains this text")
@click.option("--cloud", "cloud_mode", is_flag=True, help="Use the cloud workspace instead of local data")
@_filter_opts
def agents_cmd(tools, mcps, search, cloud_mode, days, project, provider, limit, as_json):
    """Show which agents (subagent types) ran, how often, and what they cost.

    \b
    spooling agents                     agents across all traces
    spooling agents -s expl             agents whose name contains "expl"
    spooling agents --tool Bash         agents whose runs called Bash
    spooling agents --mcp github        agents whose runs called a GitHub MCP tool
    spooling agents --cloud             workspace-wide, from Spooling Cloud
    """
    if cloud_mode:
        _reject_cloud_filters(tool=tools, mcp=mcps, days=days, project=project, provider=provider)
        from spooling.cloud import cloud_agents
        rows = cloud_agents()
        if search:
            rows = [r for r in rows if search.lower() in r["agent_type"].lower()]
        rows = rows[:limit]
        if as_json:
            return _emit_json(rows)
        table = Table(title="Agents (cloud)", show_lines=False)
        table.add_column("Agent", style="cyan")
        table.add_column("Runs", justify="right")
        for r in rows:
            table.add_row(r["agent_type"], _fmt_num(r["uses"]))
        console.print(table if rows else "[yellow]No matching agents in the cloud workspace.[/yellow]")
        return

    from spooling.insights import agent_stats
    rows = agent_stats(days=days, project=project, provider=provider, tools=list(tools) or None,
                       mcps=list(mcps) or None, search=search, limit=limit)
    if as_json:
        return _emit_json(rows)
    if not rows:
        console.print(
            "[yellow]No matching agent spans found locally.[/yellow]\n"
            "[dim]Agent runs are recorded for providers that expose subagents (currently Claude Code, via its "
            "Agent/Task tool). Run 'spooling sync' after using one, or try 'spooling agents --cloud'.\n"
            "If you use Claude Code and still see this, run 'spooling sync --reparse -p claude-code'.[/dim]"
        )
        return
    title = "Agents"
    if tools:
        title += f" that called {', '.join(tools)}"
    if mcps:
        title += f" that used MCP {', '.join(mcps)}"
    table = Table(title=title, show_lines=False)
    table.add_column("Agent", style="cyan")
    table.add_column("Runs", justify="right")
    table.add_column("Traces", justify="right")
    table.add_column("Tokens", justify="right")
    table.add_column("Est. Cost", justify="right")
    table.add_column("Avg time", justify="right", style="dim")
    for r in rows:
        table.add_row(r["name"], _fmt_num(r["runs"]), _fmt_num(r["traces"]), _fmt_num(r["tokens"]),
                      f"${r['cost']:.2f}", _fmt_ms(r["avg_ms"]))
    console.print(table)


@cli.command("traces")
@click.argument("query", required=False)
@click.option("--agent", "agents", multiple=True, help="Only traces that ran this agent (repeatable)")
@click.option("--tool", "tools", multiple=True, help="Only traces that used this tool (repeatable)")
@click.option("--mcp", "mcps", multiple=True, help="Only traces that used an MCP server matching this (repeatable)")
@click.option("--session", default=None, help="Session id (or unique prefix)")
@_filter_opts
def traces_cmd(query, agents, tools, mcps, session, days, project, provider, limit, as_json):
    """List traces, optionally filtered by agent, tool, MCP server, or free text.

    QUERY matches title, project, session id, trace id, an agent name or an MCP
    server name. --agent and --tool match the exact name, ignoring case.

    \b
    spooling traces                           latest traces
    spooling traces ses_10dd                  find by session id
    spooling traces --agent explore           traces that ran the explore agent
    spooling traces --mcp spool               traces that used an MCP server matching "spool"
    spooling traces --tool Bash --days 7      traces that used Bash this week
    """
    from spooling.insights import list_traces
    rows = list_traces(query=query, agents=list(agents) or None, tools=list(tools) or None,
                       mcps=list(mcps) or None, session=session, days=days, project=project,
                       provider=provider, limit=limit)
    if as_json:
        return _emit_json(rows)
    if not rows:
        console.print("[yellow]No traces match. Traces are created by 'spooling sync'.[/yellow]")
        return
    table = Table(title=f"Traces ({len(rows)})", show_lines=False, pad_edge=False)
    table.add_column("Date", style="dim", no_wrap=True)
    table.add_column("Title", style="cyan", max_width=22, overflow="ellipsis", no_wrap=True)
    table.add_column("Session", style="dim", no_wrap=True)
    table.add_column("Agents", max_width=12, overflow="ellipsis", no_wrap=True)
    table.add_column("MCP", max_width=12, overflow="ellipsis", no_wrap=True)
    table.add_column("Spans", justify="right", no_wrap=True)
    table.add_column("Tools", justify="right", no_wrap=True)
    table.add_column("Cost", justify="right", no_wrap=True)

    def short(names: list[str]) -> str:
        return ", ".join(names[:1]) + (f" +{len(names) - 1}" if len(names) > 1 else "") if names else "-"

    for r in rows:
        table.add_row(
            str(r["started_at"] or "")[5:10],
            r["title"] or "(untitled)",
            (r["session_id"] or "")[:10],
            short(r["agents"]),
            short(r["mcps"]),
            _fmt_num(r["span_count"]),
            _fmt_num(r["tool_count"]),
            f"${float(r['total_cost_usd'] or 0):.2f}",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Architecture (living, versioned diagrams)
# ---------------------------------------------------------------------------

@cli.group()
def arch():
    """Track and export project architecture diagrams.

    Stores a normalized, versioned architecture graph (AWS/Azure/GCP/OCI/K8s)
    linked to sessions. Renders via Graphviz/diagrams to dot/svg/png/jpg.
    """
    pass


@arch.command("record")
@click.option("--project", "-p", required=True, help="Project name")
@click.option("--file", "file_path", required=True, type=click.Path(exists=True), help="Graph JSON file (nodes/edges)")
@click.option("--provider", default=None, help="Primary provider (aws|azure|gcp|oci|k8s|generic)")
@click.option("--source", default="manual", help="Source: manual|iac|session|import")
@click.option("--session-id", default=None, help="Link to a session id")
@click.option("--commit", "commit_sha", default=None, help="Link to a git commit")
@click.option("--note", default=None, help="Note for this version")
def arch_record(project, file_path, provider, source, session_id, commit_sha, note):
    """Record an architecture version from a graph JSON file."""
    import json
    from spooling.architecture import ArchGraph, save_version
    data = json.loads(open(file_path).read())
    data.setdefault("project", project)
    if provider:
        data["provider"] = provider
    v = save_version(ArchGraph.from_dict(data), source=source, session_id=session_id, commit_sha=commit_sha, note=note)
    console.print(f"[green]Recorded[/green] {v['id']}  project={v['project']}  nodes={v['node_count']} edges={v['edge_count']}")


@arch.command("list")
@click.option("--project", "-p", default=None, help="Filter by project")
@click.option("-n", "--limit", default=20, help="Max versions")
def arch_list(project, limit):
    """List architecture versions."""
    from spooling.architecture import list_versions
    rows = list_versions(project=project, limit=limit)
    if not rows:
        console.print("[yellow]No architecture versions recorded.[/yellow]")
        return
    table = Table(title="Architecture versions", show_lines=False)
    table.add_column("ID", style="cyan")
    table.add_column("Project")
    table.add_column("Provider")
    table.add_column("Source")
    table.add_column("Session", style="dim")
    table.add_column("Created", style="dim")
    for r in rows:
        table.add_row(r["id"], r["project"], r.get("provider") or "-", r.get("source") or "-", (r.get("session_id") or "-")[:12], (r.get("created_at") or "")[:19])
    console.print(table)


@arch.command("show")
@click.option("--project", "-p", default=None, help="Project name (latest version)")
@click.option("--id", "version_id", default=None, help="Version id (or prefix)")
def arch_show(project, version_id):
    """Show an architecture version (summary + node list)."""
    from spooling.architecture import get_version
    v = get_version(version_id=version_id, project=project)
    if not v:
        console.print("[yellow]No architecture version found.[/yellow]")
        return
    g = v["graph"]
    console.print(Panel(f"[bold]{g['project']}[/bold] ({g.get('provider','generic')})  v={v['id']}  source={v.get('source')}  session={v.get('session_id') or '-'}", title="Architecture"))
    t = Table(show_lines=False)
    t.add_column("Node"); t.add_column("Kind"); t.add_column("Provider"); t.add_column("Resource"); t.add_column("Cluster")
    for n in g.get("nodes", []):
        t.add_row(n["id"], n.get("kind",""), n.get("provider",""), n.get("resource_type",""), n.get("cluster",""))
    console.print(t)
    if g.get("edges"):
        e = Table(title="Edges", show_lines=False)
        e.add_column("Source"); e.add_column("->"); e.add_column("Target"); e.add_column("Label")
        for ed in g["edges"]:
            e.add_row(ed["source"], ed.get("kind","->") or "->", ed["target"], ed.get("label",""))
        console.print(e)


@arch.command("export")
@click.option("--project", "-p", default=None, help="Project name (latest version)")
@click.option("--id", "version_id", default=None, help="Version id (or prefix)")
@click.option("--format", "fmt", default="svg", type=click.Choice(["dot","svg","png","jpg"]), help="Output format")
@click.option("-o", "--out", "out_path", required=True, help="Output file path")
def arch_export(project, version_id, fmt, out_path):
    """Export an architecture diagram to dot/svg/png/jpg."""
    from spooling.architecture import get_version, export_graph, ArchGraph
    v = get_version(version_id=version_id, project=project)
    if not v:
        console.print("[red]No architecture version found.[/red]")
        raise SystemExit(1)
    g = ArchGraph.from_dict(v["graph"])
    try:
        p = export_graph(g, out_path, fmt=fmt)
    except Exception as e:
        console.print(f"[red]Export failed:[/red] {e}")
        raise SystemExit(1)
    console.print(f"[green]Wrote[/green] {p}")


@arch.command("diff")
@click.option("--project", "-p", required=True, help="Project name")
@click.option("--since", "since_version", default=None, help="Compare latest against this version id (default: previous)")
def arch_diff(project, since_version):
    """Diff the latest architecture against a previous version."""
    from spooling.architecture import diff_project
    d = diff_project(project, since_version=since_version)
    if d.get("error"):
        console.print(f"[yellow]{d['error']}[/yellow]")
        return
    s = d["summary"]
    console.print(Panel(f"{project}  {d['old_version']} -> {d['new_version']}", title="Architecture diff"))
    console.print(f"nodes: +{s['added_nodes']} -{s['removed_nodes']} ~{s['changed_nodes']}   edges: +{s['added_edges']} -{s['removed_edges']}")
    for n in d["added_nodes"]:
        console.print(f"  [green]+ node[/green] {n['id']} ({n.get('provider')}/{n.get('kind')})")
    for n in d["removed_nodes"]:
        console.print(f"  [red]- node[/red] {n['id']}")
    for n in d["changed_nodes"]:
        console.print(f"  [yellow]~ node[/yellow] {n['id']}")
    for e in d["added_edges"]:
        console.print(f"  [green]+ edge[/green] {e['source']} -> {e['target']} {e.get('label','')}")
    for e in d["removed_edges"]:
        console.print(f"  [red]- edge[/red] {e['source']} -> {e['target']} {e.get('label','')}")


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------

@cli.group()
def token():
    """Manage the MCP tunnel authentication token.

    The token secures the public tunnel endpoint so only authorised clients
    can query your sessions.  Generate it once, then restart the MCP server
    to enforce it.

    \b
    Quick-start:
      spooling token generate   # create & save a token
      spooling mcp              # MCP server now requires the token
      spooling tunnel           # shows the config snippet with the token
    """


@token.command("generate")
@click.option("--force", "-f", is_flag=True, help="Replace an existing token without prompting.")
def token_generate(force):
    """Generate and save a new tunnel token.

    Replaces any existing token.  Restart the MCP server afterwards so it
    picks up the new value.
    """
    from spooling.tunnel_auth import generate_token, load_token, save_token

    existing = load_token()
    if existing and not force:
        console.print("[yellow]A token already exists.[/yellow]  Use [bold]--force[/bold] to replace it, or [bold]spooling token show[/bold] to view it.")
        return

    tok = generate_token()
    save_token(tok)
    console.print()
    console.print("[green]Token generated and saved.[/green]")
    console.print()
    console.print(f"  [bold cyan]Token:[/bold cyan] [bold]{tok}[/bold]")
    console.print()
    console.print("[dim]Next steps:[/dim]")
    console.print("  1. Restart [bold]spooling mcp[/bold] so it enforces the token.")
    console.print("  2. Run [bold]spooling tunnel[/bold] to get a ready-to-paste MCP config snippet.")
    console.print()


@token.command("show")
def token_show():
    """Print the current tunnel token."""
    from spooling.tunnel_auth import load_token, TOKEN_ENV_VAR, _TOKEN_FILE

    tok = load_token()
    if not tok:
        console.print("[yellow]No token configured.[/yellow]  Run [bold]spooling token generate[/bold] to create one.")
        return

    source = f"env var {TOKEN_ENV_VAR}" if __import__("os").environ.get(TOKEN_ENV_VAR) else str(_TOKEN_FILE)
    console.print()
    console.print(f"  [bold cyan]Token:[/bold cyan] [bold]{tok}[/bold]")
    console.print(f"  [dim]Source: {source}[/dim]")
    console.print()


@token.command("rotate")
def token_rotate():
    """Generate a new token, replacing the current one.

    Equivalent to [bold]spooling token generate --force[/bold].
    Restart the MCP server afterwards.
    """
    from spooling.tunnel_auth import generate_token, save_token

    tok = generate_token()
    save_token(tok)
    console.print()
    console.print("[green]Token rotated.[/green]")
    console.print()
    console.print(f"  [bold cyan]New token:[/bold cyan] [bold]{tok}[/bold]")
    console.print()
    console.print("[dim]Restart [bold]spooling mcp[/bold] to enforce the new token.[/dim]")
    console.print()


if __name__ == "__main__":
    cli()
