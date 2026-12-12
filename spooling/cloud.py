"""Spooling Cloud: push local sessions up to api.spooling.ai."""

import json
import os
import re
import signal
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import click
import httpx
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from spooling.db import get_connection
from spooling.redact import redact_messages, redact_traces

console = Console()

DEFAULT_API = "https://api.spooling.ai"

_MAX_TITLE = 4096
_MAX_SPAN_NAME = 512


def _to_iso(val) -> str | None:
    """Return an ISO-format string for *val*, whether it's already a str or a datetime."""
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return val.isoformat()


def _clean_str(raw: str | None, max_len: int) -> str | None:
    if not raw:
        return raw
    # Strip HTML tags (values occasionally capture raw HTML from page content)
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len] or None
CONFIG_PATH = Path.home() / ".config" / "spooling" / "cloud.json"


def _load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return {}


def _save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    os.chmod(CONFIG_PATH, 0o600)


def _auth_headers() -> dict:
    cfg = _load_config()
    key = cfg.get("api_key") or os.environ.get("SPOOLING_CLOUD_API_KEY")
    if not key:
        raise click.ClickException("Not logged in. Run `spooling login` first.")
    return {"Authorization": f"Bearer {key}"}


def _api_base() -> str:
    cfg = _load_config()
    return cfg.get("api_url") or os.environ.get("SPOOLING_CLOUD_URL") or DEFAULT_API


# --- Friendly network errors -------------------------------------------------
#
# Raw exceptions like "[Errno 8] nodename nor servname provided, or not known"
# tell a user nothing. Everything that talks to the cloud funnels its errors
# through _explain_error / _explain_http so they get a plain-English cause and
# the next step.

_SELF_HOST_HINT = (
    "Using a self-hosted or staging server? Point the CLI at it with\n"
    "    spooling cloud login --key sk_... --api-url https://your-host\n"
    "  or set SPOOLING_CLOUD_URL."
)


def _host_port(base: str) -> tuple[str, int]:
    try:
        u = urlparse(base)
        host = u.hostname or base
        port = u.port or (80 if u.scheme == "http" else 443)
    except ValueError:  # e.g. port out of range in a hand-typed URL
        return base, 443
    return host, port


def _exc_chain(e: BaseException):
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        e = e.__cause__ or e.__context__


_DNS_MARKERS = (
    "nodename nor servname",          # macOS
    "name or service not known",      # Linux (glibc)
    "temporary failure in name resolution",
    "no address associated with hostname",
    "getaddrinfo failed",             # Windows
    "no such host",
)


def _is_dns_error(e: BaseException) -> bool:
    for x in _exc_chain(e):
        if isinstance(x, socket.gaierror):
            return True
        if any(m in str(x).lower() for m in _DNS_MARKERS):
            return True
    return False


def _explain_error(e: BaseException, base: str) -> str:
    """Return a plain-English explanation (rich markup) for a failed request.

    Never raises: it runs inside error handlers, where a second exception would
    hide the original problem.
    """
    try:
        return _explain_error_impl(e, base)
    except Exception:  # noqa: BLE001
        return escape(str(e) or type(e).__name__)


def _explain_error_impl(e: BaseException, base: str) -> str:
    host, port = _host_port(base)
    chain = list(_exc_chain(e))
    if _is_dns_error(e):
        return (
            f"Can't reach Spooling Cloud at {escape(base)}\n"
            f"  The hostname '{escape(host)}' doesn't resolve (DNS lookup failed).\n"
            f"  Either you're offline, or that server doesn't exist (yet).\n"
            f"  - Offline or on a VPN? Check your connection and try again.\n"
            f"  - {_SELF_HOST_HINT}"
        )
    if any(isinstance(x, ConnectionRefusedError) for x in chain):
        return (
            f"Connection refused by {escape(host)}:{port}\n"
            f"  The host is reachable but nothing is listening. Is the sync server running?\n"
            f"  - {_SELF_HOST_HINT}"
        )
    if isinstance(e, httpx.TimeoutException) or any(isinstance(x, (TimeoutError, socket.timeout)) for x in chain):
        return (
            f"Timed out talking to {escape(base)}\n"
            f"  The server may be starting up or overloaded. Try again in a moment."
        )
    if any(isinstance(x, ssl.SSLError) for x in chain):
        return (
            f"TLS/SSL error connecting to {escape(host)}\n"
            f"  {escape(str(e))}\n"
            f"  Check the server's certificate, and that the URL scheme (http/https) is right."
        )
    if isinstance(e, httpx.ConnectError):
        return f"Can't connect to {escape(base)}: {escape(str(e) or type(e).__name__)}"
    return escape(str(e) or type(e).__name__)


# Stable first words of the 402 explanation, so `watch` can tell "workspace is full" from a real failure.
PLAN_LIMIT = "Free plan limit reached"


def _explain_http(e: "httpx.HTTPStatusError") -> str:
    code = e.response.status_code
    body = escape(e.response.text[:200])
    if code == 402:
        try:
            detail = e.response.json().get("detail")
        except Exception:  # noqa: BLE001 - a proxy's HTML page, an empty body...
            detail = None
        return (
            f"{PLAN_LIMIT}: this workspace can't take more on the Free plan.\n"
            f"  {escape(str(detail)) if detail else body}\n"
            f"  Nothing already pushed was removed; the rest of this push was not sent."
        )
    if code == 401:
        return (
            f"HTTP 401: the server rejected your API key.\n"
            f"  Create a new key in the admin app (Settings > API keys), then run\n"
            f"    spooling cloud login --key sk_...\n"
            f"  {body}"
        )
    if code == 403:
        return f"HTTP 403: this API key isn't allowed to do that (missing scope or no workspace).\n  {body}"
    if code == 429:
        retry = e.response.headers.get("retry-after")
        return f"HTTP 429: rate limited{f', retry in {retry}s' if retry else ''}. Slow down or try again shortly."
    if code >= 500:
        return f"HTTP {code}: the server hit an error. This is not a problem with your data; try again shortly.\n  {body}"
    return f"HTTP {code}: {body}"


def _fail(message: str) -> "None":
    """Print an error and exit non-zero so scripts and cron can detect it."""
    console.print(f"[red]{message}[/red]")
    raise click.exceptions.Exit(1)


def _preflight(base: str) -> None:
    """Fail fast, before any sync/redaction work, if the server can't be resolved.

    Only checks DNS (no request is sent, so it works with any server version).
    Connection-level problems are still reported by the request itself.
    """
    host, port = _host_port(base)
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        console.print(f"[red]{_explain_error(e, base)}[/red]")
        console.print("[dim]Nothing was sent. Your local sessions are untouched.[/dim]")
        raise click.exceptions.Exit(1)


@click.group()
def cloud():
    """Spooling Cloud: push local sessions to api.spooling.ai."""


@cloud.command("login")
@click.option("--key", default=None, help="Use an API key you already have (skips the browser)")
@click.option("--api-url", default=None, help=f"Override API base (default {DEFAULT_API})")
@click.option("--no-browser", is_flag=True, help="Print the approval link instead of opening it")
def cloud_login(key: str | None, api_url: str | None, no_browser: bool):
    """Sign in to Spooling Cloud (opens your browser), or store a key you already have."""
    cfg = _load_config()
    if api_url:
        cfg["api_url"] = api_url.rstrip("/")
    if key:
        cfg["api_key"] = key.strip()
        cfg.pop("key_prefix", None)
    else:
        from spooling.device_login import run_device_login
        base = cfg.get("api_url") or os.environ.get("SPOOLING_CLOUD_URL") or DEFAULT_API
        new_key, ws = run_device_login(base, open_browser=not no_browser)
        cfg["api_key"] = new_key
        cfg["key_prefix"] = new_key[:12]
        if ws.get("name"):
            console.print(f"[green]Approved.[/green] Sessions will be pushed to [bold]{ws['name']}[/bold].")
    _save_config(cfg)

    base = cfg.get("api_url") or DEFAULT_API
    active_key = cfg.get("api_key", "")
    key_prefix = cfg.get("key_prefix") or (active_key[:12] if active_key else "")
    try:
        r = httpx.get(f"{base}/v1/stats", headers={"Authorization": f"Bearer {cfg['api_key']}"}, timeout=10)
        r.raise_for_status()
        stats = r.json()
        console.print(f"[green]Logged in to {base}[/green]")
        if key_prefix:
            console.print(f"  key: [dim]{escape(key_prefix)}…[/dim]  (stored in {escape(str(CONFIG_PATH))})")
        console.print(f"  sessions in cloud: [bold]{stats.get('sessions', 0)}[/bold]")
    except httpx.HTTPStatusError as e:
        console.print(f"[red]Saved key, but the server rejected the check:\n  {_explain_http(e)}[/red]")
    except Exception as e:
        console.print(f"[red]Saved key, but couldn't verify it.\n  {_explain_error(e, base)}[/red]")


@cloud.command("status")
def cloud_status():
    """Show current login + cloud stats."""
    cfg = _load_config()
    if not cfg.get("api_key"):
        console.print("[yellow]Not logged in.[/yellow] Run `spooling login`.")
        return
    base = _api_base()
    key = cfg.get("api_key", "")
    key_prefix = cfg.get("key_prefix") or (key[:12] if key else "")
    try:
        r = httpx.get(f"{base}/v1/stats", headers=_auth_headers(), timeout=10)
        r.raise_for_status()
        s = r.json()
        console.print(f"API: [cyan]{base}[/cyan]")
        if key_prefix:
            console.print(f"  key: [dim]{escape(key_prefix)}…[/dim]")
        me = _fetch_me(required=False)
        if me and me.get("workspace"):
            ws = me["workspace"]
            console.print(f"  workspace: [bold]{escape(ws['name'])}[/bold] [dim]({_kind_label(ws)})[/dim]")
        console.print(f"  sessions: [bold]{s.get('sessions', 0)}[/bold]")
        console.print(f"  messages: [bold]{s.get('messages', 0)}[/bold]")
        console.print(f"  providers: [bold]{s.get('providers', 0)}[/bold]")
        console.print(f"  cost: [bold]${s.get('cost', 0):.2f}[/bold]")
    except httpx.HTTPStatusError as e:
        _fail(f"{_explain_http(e)}")
    except Exception as e:
        _fail(f"{_explain_error(e, base)}")


def _fetch_me(*, required: bool) -> dict | None:
    """GET /v1/me: who this key is and which workspaces its user belongs to.

    ``required=False`` is for best-effort extras (returns None on any problem);
    ``required=True`` explains failures and exits non-zero.
    """
    headers = _auth_headers()
    base = _api_base()
    try:
        r = httpx.get(f"{base}/v1/me", headers=headers, timeout=15)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        if not required:
            return None
        if e.response.status_code == 404:
            _fail(
                "This server is older than the CLI and can't list workspaces yet.\n"
                "  Ask your admin to redeploy it. Meanwhile `spooling cloud status`\n"
                "  shows the totals of the workspace your key belongs to."
            )
        _fail(_explain_http(e))
    except Exception as e:  # noqa: BLE001
        if not required:
            return None
        _fail(_explain_error(e, base))


def _kind_label(w: dict) -> str:
    return "Personal" if w.get("kind") == "personal" else "Team"


@cloud.command("whoami")
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of text")
def cloud_whoami(as_json: bool):
    """Show which account and workspace (team) this CLI pushes to.

    The workspace is decided by the API key you logged in with. Use
    `spooling cloud teams` to see every workspace you belong to.
    """
    me = _fetch_me(required=True)
    if as_json:
        click.echo(json.dumps(me, indent=2))
        return
    user, ws = me["user"], me.get("workspace")
    who = user.get("email") or user.get("name") or user.get("id")
    cfg = _load_config()
    key = cfg.get("api_key", "")
    key_prefix = cfg.get("key_prefix") or (key[:12] if key else "")
    console.print(f"Account:   [bold]{escape(str(who))}[/bold]")
    if ws:
        role = f", you are {ws['role']}" if ws.get("role") else ""
        members = f", {ws['members']} member{'s' if ws['members'] != 1 else ''}" if ws.get("members") is not None else ""
        console.print(f"Workspace: [bold cyan]{escape(ws['name'])}[/bold cyan] [dim]({_kind_label(ws)}{role}{members}, {ws.get('plan', 'free')} plan)[/dim]")
    console.print(f"API:       [dim]{_api_base()}[/dim]")
    if key_prefix:
        console.print(f"Key:       [dim]{escape(key_prefix)}…[/dim]")
    console.print("[dim]`spooling push` sends sessions to this workspace. See all of yours with `spooling cloud teams`.[/dim]")


@cloud.command("teams")
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of a table")
def cloud_teams(as_json: bool):
    """List every workspace (personal + teams) your account belongs to.

    The row marked ``<- this key`` is where `spooling push` sends sessions.
    To push somewhere else, log in with that team's API key:
    `spooling cloud login --key sk_<team-key>`.
    """
    me = _fetch_me(required=True)
    if as_json:
        click.echo(json.dumps(me["workspaces"], indent=2))
        return
    rows = me["workspaces"]
    table = Table(title="Your workspaces", show_lines=False)
    table.add_column("Workspace", style="cyan")
    table.add_column("Type")
    table.add_column("Your role")
    table.add_column("Members", justify="right")
    table.add_column("Plan", style="dim")
    table.add_column("")
    for w in rows:
        table.add_row(
            escape(w["name"]), _kind_label(w), w.get("role") or "-",
            str(w["members"]) if w.get("members") is not None else "-",
            w.get("plan", "free"),
            "[green]<- this key[/green]" if w.get("current") else "",
        )
    console.print(table if rows else "[yellow]No workspaces found for this account.[/yellow]")
    console.print("[dim]A key pushes to one workspace. Switch with `spooling cloud login --key sk_<that team's key>`.[/dim]")


@cloud.command("logout")
def cloud_logout():
    """Remove the stored API key."""
    cfg = _load_config()
    cfg.pop("api_key", None)
    _save_config(cfg)
    console.print("[green]Logged out.[/green]")


def _collect_sessions(
    limit: int,
    since: datetime | None,
    project: str | None = None,
    cwd_substr: str | None = None,
    title_substr: str | None = None,
) -> list[dict]:
    """Read up to `limit` sessions newer than `since` from the local DB.

    Filters (all case-insensitive, all optional):
      ``project``      session's project column equals this exactly
      ``cwd_substr``   session's cwd contains this substring
      ``title_substr`` session's title contains this substring (useful when
the agent was launched from the home dir so the cwd
                       is generic but the project name is in the title)
    """
    conn = get_connection()
    try:
        clauses: list[str] = []
        params: list = []
        if since is not None:
            clauses.append("(started_at IS NULL OR started_at >= %s)")
            params.append(since)
        if project is not None:
            clauses.append("LOWER(project) = LOWER(%s)")
            params.append(project)
        if cwd_substr is not None:
            clauses.append("cwd ILIKE %s")
            params.append(f"%{cwd_substr}%")
        if title_substr is not None:
            clauses.append("title ILIKE %s")
            params.append(f"%{title_substr}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = conn.execute(
            f"""SELECT id, provider_id, project, title, cwd, started_at, ended_at,
                       message_count, tool_call_count,
                       estimated_input_tokens, estimated_output_tokens, estimated_cost_usd,
                       model
                FROM sessions
                {where}
                ORDER BY started_at DESC NULLS LAST
                LIMIT %s""",
            tuple(params),
        ).fetchall()
        sessions = []
        for r in rows:
            sid = r["id"]
            msgs = conn.execute(
                """SELECT role, content, timestamp,
                          ROW_NUMBER() OVER (ORDER BY timestamp NULLS LAST, id) - 1 AS seq
                   FROM messages WHERE session_id = %s
                   ORDER BY timestamp NULLS LAST, id""",
                (sid,),
            ).fetchall()
            sessions.append({
                "id": sid,
                "provider_id": r["provider_id"],
                "project": r["project"],
                "title": _clean_str(r["title"], _MAX_TITLE),
                "cwd": r["cwd"],
                "started_at": _to_iso(r["started_at"]),
                "ended_at": _to_iso(r["ended_at"]),
                "message_count": r["message_count"] or 0,
                "tool_call_count": r["tool_call_count"] or 0,
                "input_tokens": r["estimated_input_tokens"] or 0,
                "output_tokens": r["estimated_output_tokens"] or 0,
                "estimated_cost_usd": float(r["estimated_cost_usd"] or 0),
                "model": r["model"],
                "messages": [
                    {
                        "role": m["role"],
                        "content": (m["content"] or "")[:20000],
                        "sequence": int(m["seq"]),
                        "timestamp": _to_iso(m["timestamp"]),
                    }
                    for m in msgs
                ],
            })
        return sessions
    finally:
        conn.close()


def _collect_traces(session_ids: list[str]) -> list[dict]:
    """Pull traces + spans + span_events for a list of session_ids.

    Each trace becomes a JSON-serializable dict ready for the
    /v1/traces/batch endpoint. Spans are sorted by sequence so the
    server's parent-before-child invariant holds, and span_events
    ride along on each span.
    """
    if not session_ids:
        return []

    def _ts(v) -> str | None:
        """Return an ISO-8601 string regardless of whether v is a datetime or str."""
        if v is None:
            return None
        if isinstance(v, str):
            return v
        return v.isoformat()

    def _json(v, default):
        """Return a parsed object regardless of whether v is already parsed or a JSON string."""
        if v is None:
            return default
        if isinstance(v, str):
            import json as _json_mod
            try:
                return _json_mod.loads(v)
            except Exception:
                return default
        return v
    conn = get_connection()
    try:
        placeholders = ", ".join(["%s"] * len(session_ids))
        traces = conn.execute(
            f"""SELECT id, session_id, provider_id, project, title,
                      started_at, ended_at, duration_ms,
                      span_count, agent_count, tool_count, llm_count, error_count,
                      total_input_tokens, total_output_tokens,
                      total_cache_read_tokens, total_cache_write_tokens,
                      total_cost_usd, cwd, git_branch, model,
                      vendor_count, top_vendors, attrs
               FROM traces WHERE session_id IN ({placeholders})""",
            tuple(session_ids),
        ).fetchall()

        out: list[dict] = []
        for t in traces:
            tid = t["id"]
            spans = conn.execute(
                """SELECT id, parent_id, kind, name, status,
                          started_at, ended_at, duration_ms, depth, sequence,
                          input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                          cost_usd, model, tool_name, tool_input, tool_output, tool_is_error,
                          agent_type, agent_prompt, vendor, category, attrs
                   FROM spans WHERE trace_id = %s ORDER BY sequence""",
                (tid,),
            ).fetchall()

            spans_payload: list[dict] = []
            for s in spans:
                events = conn.execute(
                    """SELECT name, timestamp, attrs
                       FROM span_events WHERE span_id = %s ORDER BY id""",
                    (s["id"],),
                ).fetchall()
                spans_payload.append({
                    "id": s["id"],
                    "parent_id": s["parent_id"],
                    "kind": s["kind"],
                    "name": _clean_str(s["name"], _MAX_SPAN_NAME),
                    "status": s["status"] or "ok",
                    "started_at": _ts(s["started_at"]),
                    "ended_at": _ts(s["ended_at"]),
                    "duration_ms": int(s["duration_ms"] or 0),
                    "depth": int(s["depth"] or 0),
                    "sequence": int(s["sequence"] or 0),
                    "input_tokens": int(s["input_tokens"] or 0),
                    "output_tokens": int(s["output_tokens"] or 0),
                    "cache_read_tokens": int(s["cache_read_tokens"] or 0),
                    "cache_write_tokens": int(s["cache_write_tokens"] or 0),
                    "cost_usd": float(s["cost_usd"] or 0),
                    "model": s["model"],
                    "tool_name": s["tool_name"],
                    "tool_input": _json(s["tool_input"], None),
                    "tool_output": (s["tool_output"] or "")[:200000] if s["tool_output"] else None,
                    "tool_is_error": bool(s["tool_is_error"]),
                    "agent_type": s["agent_type"],
                    "agent_prompt": (s["agent_prompt"] or "")[:200000] if s["agent_prompt"] else None,
                    "vendor": s["vendor"],
                    "category": s["category"],
                    "attrs": _json(s["attrs"], {}),
                    "events": [
                        {
                            "name": e["name"],
                            "timestamp": _ts(e["timestamp"]),
                            "attrs": _json(e["attrs"], {}),
                        }
                        for e in events
                    ],
                })

            out.append({
                "id": tid,
                "session_id": t["session_id"],
                "provider_id": t["provider_id"],
                "project": t["project"],
                "title": _clean_str(t["title"], _MAX_TITLE),
                "started_at": _ts(t["started_at"]),
                "ended_at": _ts(t["ended_at"]),
                "duration_ms": int(t["duration_ms"] or 0),
                "span_count": int(t["span_count"] or 0),
                "agent_count": int(t["agent_count"] or 0),
                "tool_count": int(t["tool_count"] or 0),
                "llm_count": int(t["llm_count"] or 0),
                "error_count": int(t["error_count"] or 0),
                "total_input_tokens": int(t["total_input_tokens"] or 0),
                "total_output_tokens": int(t["total_output_tokens"] or 0),
                "total_cache_read_tokens": int(t["total_cache_read_tokens"] or 0),
                "total_cache_write_tokens": int(t["total_cache_write_tokens"] or 0),
                "total_cost_usd": float(t["total_cost_usd"] or 0),
                "cwd": t["cwd"],
                "git_branch": t["git_branch"],
                "model": t["model"],
                "vendor_count": int(t["vendor_count"] or 0),
                "top_vendors": _json(t["top_vendors"], []),
                "attrs": _json(t["attrs"], {}),
                "spans": spans_payload,
            })
        return out
    finally:
        conn.close()


def _push_trace_batches(
    traces: list[dict],
    batch_size: int,
    base: str,
    headers: dict,
    log,
) -> tuple[int, int, int, str | None]:
    """POST traces+spans+events to /v1/traces/batch in chunks.

    Returns ``(accepted, rejected, spans_inserted, error)``. The
    cloud rejects traces whose session_id isn't in this workspace,
    so push sessions FIRST and only push traces for those that
    landed.
    """
    if not traces:
        return 0, 0, 0, None
    accepted = 0
    rejected = 0
    spans_total = 0
    with httpx.Client(timeout=180) as client:
        for i in range(0, len(traces), batch_size):
            chunk = traces[i:i + batch_size]
            try:
                r = client.post(
                    f"{base}/v1/traces/batch",
                    headers=headers,
                    json={"traces": chunk},
                )
                if r.status_code == 404:
                    return (
                        accepted,
                        rejected,
                        spans_total,
                        "Cloud doesn't support `/v1/traces/batch` yet (server is older than 2026-04-30). Ask your admin to redeploy.",
                    )
                r.raise_for_status()
                data = r.json()
                acc = int(data.get("accepted", 0))
                rej = int(data.get("rejected", 0))
                spans = int(data.get("spans_inserted", 0))
                accepted += acc
                rejected += rej
                spans_total += spans
                if rej:
                    log(
                        f"  pushed {acc} trace(s), {spans} span(s)  "
                        f"[yellow]rejected {rej}[/yellow]"
                    )
                else:
                    log(f"  pushed {acc} trace(s), {spans} span(s)")
            except httpx.HTTPStatusError as e:
                return accepted, rejected, spans_total, _explain_http(e)
            except Exception as e:
                return accepted, rejected, spans_total, _explain_error(e, base)
    return accepted, rejected, spans_total, None


def _push_batches(
    sessions: list[dict],
    batch: int,
    base: str,
    headers: dict,
    log,
    copy: bool = False,
) -> tuple[int, int, str | None]:
    """POST sessions to /v1/sessions/batch in chunks.

    Returns ``(accepted, rejected, error)``. The cloud rejects sessions
    whose IDs are already owned by another workspace; the CLI surfaces
    that count so the user can react (use ``--copy`` to share into the
    new workspace as fresh rows, or ``spooling cloud delete`` to free the
    IDs in the source workspace).

    When ``copy=True`` the server rewrites session IDs deterministically
    so the same source session can live in multiple workspaces.
    """
    if not sessions:
        return 0, 0, None
    total = 0
    rejected = 0
    with httpx.Client(timeout=60) as client:
        for i in range(0, len(sessions), batch):
            chunk = sessions[i:i + batch]
            try:
                payload: dict = {"sessions": chunk}
                if copy:
                    payload["copy"] = True
                r = client.post(f"{base}/v1/sessions/batch", headers=headers, json=payload)
                r.raise_for_status()
                data = r.json()
                accepted = data.get("accepted", 0)
                rej = data.get("rejected", 0)
                total += accepted
                rejected += rej
                if rej:
                    log(f"  pushed {accepted} sessions  [yellow]rejected {rej}[/yellow]")
                else:
                    log(f"  pushed {accepted} sessions")
            except httpx.HTTPStatusError as e:
                return total, rejected, _explain_http(e)
            except Exception as e:
                return total, rejected, _explain_error(e, base)
    return total, rejected, None


def _sync_local(log=console.print) -> None:
    """Ingest new/updated provider sessions into the local DB before pushing.

    `push` only reads the local DB, so without this step sessions created since
    the last `spooling sync` (or `spooling watch`) would be silently skipped.
    Embeddings are skipped (push doesn't use them and they dominate runtime);
    run `spooling sync` or `spooling watch` for local semantic search.
    A failure here is non-fatal: we warn and push whatever is already local.
    """
    from spooling.ingest import sync as do_sync

    log("[dim]Syncing local sessions before push…[/dim]")
    try:
        do_sync(embed=False)
    except Exception as e:  # noqa: BLE001
        log(f"[yellow]Local sync failed ({e}); pushing what's already in the local DB.[/yellow]")


_SYNC_OPTION = click.option(
    "--sync/--no-sync",
    "do_sync",
    default=True,
    show_default=True,
    help="Ingest new provider sessions into the local DB before pushing. Use --no-sync to push only what is already local.",
)


@click.command()
@click.option("--limit", default=100, help="Max sessions to push per run")
@click.option("--batch", default=20, help="Sessions per request")
@click.option(
    "--project",
    default=None,
    help="Only push sessions whose project name matches exactly. Pair with `spooling cost breakdown --by project` to discover names.",
)
@click.option(
    "--cwd",
    "cwd_substr",
    default=None,
    help="Only push sessions whose working directory contains this substring (case-insensitive).",
)
@click.option(
    "--title",
    "title_substr",
    default=None,
    help="Only push sessions whose title contains this substring (case-insensitive). Useful when the agent was launched from the home dir so all sessions share a generic cwd, but the project name is in the title (e.g. `--title islet`).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show which sessions would be pushed and exit. No network call.",
)
@click.option(
    "--copy",
    is_flag=True,
    help="Share sessions you've already pushed elsewhere. The cloud writes them as fresh rows in this workspace under deterministically rewritten IDs, so the same source session can live in multiple workspaces. Idempotent on repeat.",
)
@click.option(
    "--with-spans",
    "with_spans",
    is_flag=True,
    help="Also push trace + span data (per-LLM-call usage, model, cost, tool boundaries, agent boundaries) for each session. Required for the cloud admin GUI's Traces page to show meaningful data. Not yet compatible with --copy.",
)
@click.option(
    "--no-redact",
    "no_redact",
    is_flag=True,
    help="Skip the client-side secret redactor. By default spool scrubs secrets (Snowflake/AWS/GitHub/OpenAI/Anthropic/Stripe tokens, PEM private keys, KEY=VALUE lines whose key looks sensitive) before pushing. Use this only if you're sure the content is clean and you need raw values.",
)
@_SYNC_OPTION
def push(limit: int, batch: int, project: str | None, cwd_substr: str | None, title_substr: str | None, dry_run: bool, copy: bool, with_spans: bool, no_redact: bool, do_sync: bool):
    """Push local sessions up to Spooling Cloud.

    Without filters, this pushes the most recent ``--limit`` sessions from
    every project on this laptop into the workspace your CLI is logged
    into. Pass ``--project``, ``--cwd``, or ``--title`` to scope which
    sessions go up. Filters combine with AND.

    Two scoping patterns:

    \b
    1. Filtered push from one workspace — clean per-workspace separation:
       spooling cloud login --key sk_<team-key>
       spooling push --cwd toebox

    \b
    2. Copy share — same sessions live in multiple workspaces:
       spooling cloud login --key sk_<team-key>
       spooling push --cwd toebox --copy

    \b
    3. When the cwd is generic (e.g. agent launched from ~):
       spooling push --title islet --copy
    """
    if with_spans and copy:
        console.print(
            "[red]--with-spans is not compatible with --copy yet. "
            "Trace IDs reference span IDs which reference parent span IDs; "
            "remapping all of those for copy mode is a separate change. "
            "Run sessions with --copy first, then re-run without --copy "
            "in the destination workspace to push spans.[/red]"
        )
        return
    headers = _auth_headers()
    base = _api_base()
    if not dry_run:
        _preflight(base)  # fail fast, before syncing and redacting, if the server can't be reached
    if do_sync:
        _sync_local()
    sessions = _collect_sessions(
        limit=limit,
        since=None,
        project=project,
        cwd_substr=cwd_substr,
        title_substr=title_substr,
    )
    if not sessions:
        console.print("[yellow]No local sessions match.[/yellow]")
        return

    # Client-side secret redaction. Default-on; opt-out with --no-redact.
    if not no_redact:
        total_redactions = 0
        sessions_with_hits = 0
        for s in sessions:
            _, n = redact_messages(s.get("messages") or [])
            if n:
                total_redactions += n
                sessions_with_hits += 1
        if total_redactions:
            console.print(
                f"[dim]Redacted {total_redactions} secret(s) across "
                f"{sessions_with_hits} session(s) before push. "
                f"Use [bold]--no-redact[/bold] to disable.[/dim]"
            )

    if dry_run:
        mode = "copy" if copy else "push"
        if with_spans:
            mode = f"{mode} + spans"
        console.print(f"[dim]Dry run ({mode}): {len(sessions)} session(s) would land in {base}[/dim]")
        for s in sessions[:20]:
            title = (s.get("title") or "(untitled)")[:60]
            console.print(f"  [cyan]{s.get('project') or '-'}[/cyan]  {title}")
        if len(sessions) > 20:
            console.print(f"  ... and {len(sessions) - 20} more")
        if with_spans:
            traces = _collect_traces([s["id"] for s in sessions])
            span_count = sum(len(t.get("spans") or []) for t in traces)
            console.print(
                f"[dim]  + {len(traces)} trace(s) with {span_count} span(s) ready[/dim]"
            )
        return
    total, rejected, err = _push_batches(sessions, batch, base, headers, console.print, copy=copy)
    if err:
        _fail(err)
    if rejected:
        console.print(
            f"[green]Done.[/green] {total} sessions synced to {base} "
            f"([yellow]{rejected} rejected — IDs already owned by another workspace[/yellow])"
        )
        console.print(
            "[dim]To share these sessions into this workspace too, "
            "re-run with `--copy`. To move them instead (delete from the "
            "other workspace), see `spooling cloud delete --help`.[/dim]"
        )
    else:
        console.print(f"[green]Done.[/green] {total} sessions synced to {base}")

    if with_spans and total > 0:
        # Push traces only for sessions that landed. Cloud will reject
        # any whose session isn't in this workspace anyway, but pre-
        # filtering keeps the request payload smaller.
        accepted_ids = [s["id"] for s in sessions]
        traces = _collect_traces(accepted_ids)
        if traces and not no_redact:
            _, span_redactions = redact_traces(traces)
            if span_redactions:
                console.print(
                    f"[dim]Redacted {span_redactions} secret(s) inside spans "
                    f"(tool_input/tool_output/agent_prompt/attrs) before push.[/dim]"
                )
        if not traces:
            console.print(
                "[dim]No traces found for those sessions (likely the "
                "session_id has no rows in the local traces table — "
                "re-run `spooling sync` to regenerate).[/dim]"
            )
            return
        # Smaller per-batch fanout because each trace can carry many spans.
        trace_batch_size = max(1, min(20, batch // 2 or 5))
        console.print(f"[dim]Pushing {len(traces)} trace(s) with spans to {base}…[/dim]")
        t_acc, t_rej, t_spans, t_err = _push_trace_batches(
            traces, trace_batch_size, base, headers, console.print,
        )
        if t_err:
            _fail(f"Sessions were pushed, but the trace/span upload failed:\n  {t_err}")
        msg = f"[green]Done.[/green] {t_acc} trace(s) and {t_spans} span(s) synced"
        if t_rej:
            msg += f" ([yellow]{t_rej} trace(s) rejected[/yellow])"
        console.print(msg)


@cloud.command("watch")
@click.option("--interval", default=60, show_default=True, help="Seconds between push cycles")
@click.option("--limit", default=1000, show_default=True, help="Max sessions per cycle")
@click.option("--batch", default=20, show_default=True, help="Sessions per request")
@click.option("--lookback", default=10, show_default=True, help="Minutes to overlap on each cycle to catch updated sessions")
@click.option(
    "--no-redact",
    "no_redact",
    is_flag=True,
    help="Skip the client-side secret redactor (see `spooling push --help`).",
)
@_SYNC_OPTION
def cloud_watch(interval: int, limit: int, batch: int, lookback: int, no_redact: bool, do_sync: bool):
    """Continuously push new local sessions to Spooling Cloud (Ctrl+C to stop)."""
    headers = _auth_headers()
    base = _api_base()

    cfg = _load_config()
    last = cfg.get("last_push_at")
    watermark: datetime | None = datetime.fromisoformat(last) if last else None

    stop = {"flag": False}
    def _handle(_sig, _frm):
        stop["flag"] = True
        console.print("\n[yellow]Stopping after current cycle…[/yellow]")
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    console.print(f"[cyan]Watching local sessions → {base}[/cyan]")
    console.print(f"  interval: {interval}s · lookback: {lookback}m · starting watermark: {watermark or 'none (full first push)'}")
    limit_warned = False

    while not stop["flag"]:
        cycle_started = datetime.now(timezone.utc)
        # Re-read each cycle so a manual `spooling cloud login` change is picked up.
        headers = _auth_headers()
        since = (watermark - timedelta(minutes=lookback)) if watermark else None

        if do_sync:
            _sync_local(log=lambda *_a, **_k: None)

        try:
            sessions = _collect_sessions(limit=limit, since=since)
        except Exception as e:
            console.print(f"[red]DB error: {e}[/red]")
            sessions = []

        if sessions:
            ts = cycle_started.strftime("%H:%M:%S")
            console.print(f"[dim]{ts}[/dim] {len(sessions)} candidate session(s) since {since or 'beginning'}")
            if not no_redact:
                redaction_count = 0
                for s in sessions:
                    _, n = redact_messages(s.get("messages") or [])
                    redaction_count += n
                if redaction_count:
                    console.print(f"  [dim]Redacted {redaction_count} secret(s) before push[/dim]")
            total, rejected, err = _push_batches(sessions, batch, base, headers, console.print)
            if err and err.startswith(PLAN_LIMIT):
                # A full workspace will not fix itself, so say it clearly once and then stay quiet instead of repeating it.
                if not limit_warned:
                    console.print(f"[red]{err}[/red]")
                    console.print("  [dim]Watch keeps running and tries again each cycle, so it resumes as soon as you upgrade or free some space.[/dim]")
                    limit_warned = True
                else:
                    console.print(f"[dim]{ts}[/dim] [yellow]still at the Free plan limit; nothing was sent[/yellow]")
            elif err:
                console.print(f"[red]{err.splitlines()[0]}[/red] (will retry next cycle)")
            else:
                limit_warned = False
                # Advance watermark to the cycle start; the lookback window catches
                # sessions whose started_at slid backwards or whose messages were
                # appended after the original started_at.
                watermark = cycle_started
                cfg = _load_config()
                cfg["last_push_at"] = watermark.isoformat()
                _save_config(cfg)
                rej_note = f" · [yellow]{rejected} rejected (cross-workspace)[/yellow]" if rejected else ""
                console.print(f"  [green]✓[/green] {total} accepted{rej_note} · watermark → {watermark.strftime('%H:%M:%S')}")
        # else: silent — no new work this cycle.

        # Sleep in 1s slices so Ctrl+C is responsive even with long intervals.
        slept = 0
        while slept < interval and not stop["flag"]:
            time.sleep(1)
            slept += 1

    console.print("[green]Stopped.[/green]")


@cloud.command("delete")
@click.option(
    "--project",
    default=None,
    help="Delete cloud sessions whose project name matches exactly.",
)
@click.option(
    "--cwd",
    "cwd_substr",
    default=None,
    help="Delete cloud sessions whose working directory contains this substring.",
)
@click.option(
    "--session-id",
    "session_id",
    default=None,
    help="Delete a single cloud session by its id. Use when project/cwd filters can't isolate it (e.g. seed data with project=null).",
)
@click.option(
    "--all",
    "delete_all",
    is_flag=True,
    help="Delete every session in the workspace this key authenticates to. Requires --yes.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print which sessions would be deleted and exit. No network mutation.",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Skip the confirmation prompt. Required with --all.",
)
def cloud_delete(project: str | None, cwd_substr: str | None, session_id: str | None, delete_all: bool, dry_run: bool, yes: bool):
    """Delete cloud sessions in the workspace this key authenticates to.

    Use this when a session ID is owned by the wrong workspace (typically
    after pushing personal sessions and then trying to push them again to
    a team workspace). Delete from the wrong workspace, then `spooling push`
    under the right workspace's key.

    Filters scope what gets deleted. Without filters, --all is required.
    """
    if not (project or cwd_substr or session_id or delete_all):
        console.print("[red]Pass --project, --cwd, --session-id, or --all.[/red]")
        return
    if delete_all and not yes:
        console.print("[red]--all is destructive. Re-run with --yes to confirm.[/red]")
        return

    headers = _auth_headers()
    base = _api_base()
    _preflight(base)
    params = {"dry_run": "true" if dry_run else "false"}
    if project:
        params["project"] = project
    if cwd_substr:
        params["cwd_substr"] = cwd_substr
    if session_id:
        params["id"] = session_id

    try:
        with httpx.Client(timeout=60) as client:
            r = client.delete(f"{base}/v1/sessions", headers=headers, params=params)
        if r.status_code == 404:
            console.print(
                "[red]This Spooling Cloud doesn't support `spooling cloud delete` yet "
                "(server is older than 2026-04-27). Ask your admin to redeploy.[/red]"
            )
            return
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPStatusError as e:
        console.print(f"[red]{_explain_http(e)}[/red]")
        return
    except Exception as e:
        console.print(f"[red]{_explain_error(e, base)}[/red]")
        return

    matched = data.get("matched", 0)
    deleted = data.get("deleted", 0)
    sessions = data.get("sessions") or []

    if dry_run:
        console.print(f"[dim]Dry run: {matched} session(s) would be deleted from {base}[/dim]")
        for s in sessions[:20]:
            title = (s.get("title") or "(untitled)")[:60]
            console.print(f"  [cyan]{s.get('project') or '-'}[/cyan]  {title}")
        if matched > 20:
            console.print(f"  ... and {matched - 20} more")
        return

    console.print(f"[green]Deleted[/green] {deleted} session(s) from {base}")


# --- Pull (cloud → local) ---------------------------------------------------


def _store_cloud_session_locally(
    session: dict,
    messages: list[dict],
) -> str | None:
    """Upsert a cloud session + its messages into the local Spooling DB.

    Returns the session id on success, ``None`` on DB error.
    """
    from datetime import datetime as _dt

    conn = get_connection()
    try:
        sid = session["id"]
        started = _dt.fromisoformat(session["started_at"]) if session.get("started_at") else None
        ended = _dt.fromisoformat(session["ended_at"]) if session.get("ended_at") else None

        conn.execute(
            """INSERT INTO sessions (
                id, provider_id, project, title, cwd,
                started_at, ended_at, message_count, tool_call_count,
                estimated_input_tokens, estimated_output_tokens, estimated_cost_usd, model
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                provider_id = EXCLUDED.provider_id,
                project = EXCLUDED.project,
                title = EXCLUDED.title,
                cwd = EXCLUDED.cwd,
                started_at = EXCLUDED.started_at,
                ended_at = EXCLUDED.ended_at,
                message_count = EXCLUDED.message_count,
                tool_call_count = EXCLUDED.tool_call_count,
                estimated_input_tokens = EXCLUDED.estimated_input_tokens,
                estimated_output_tokens = EXCLUDED.estimated_output_tokens,
                estimated_cost_usd = EXCLUDED.estimated_cost_usd,
                model = EXCLUDED.model""",
            (
                sid,
                session.get("provider_id", "cloud"),
                session.get("project"),
                session.get("title"),
                session.get("cwd"),
                started,
                ended,
                session.get("message_count", len(messages)),
                session.get("tool_call_count", 0),
                session.get("input_tokens", 0),
                session.get("output_tokens", 0),
                session.get("estimated_cost_usd", 0.0),
                session.get("model"),
            ),
        )

        if messages:
            for m in messages:
                msg_id = f"{sid}-{m.get('sequence', 0)}"
                ts = _dt.fromisoformat(m["timestamp"]) if m.get("timestamp") else None
                conn.execute(
                    """INSERT INTO messages (id, session_id, role, content, timestamp)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (id) DO NOTHING""",
                    (msg_id, sid, m["role"], m.get("content", ""), ts),
                )
        conn.commit()
        return sid
    except Exception as exc:
        console.print(f"[red]  Error storing session {session.get('id', '?')}: {exc}[/red]")
        conn.rollback()
        return None
    finally:
        conn.close()


def _pull_sessions(
    limit: int,
    batch: int,
    base: str,
    headers: dict,
    since: datetime | None,
    log,
) -> tuple[int, int, str | None]:
    """Fetch sessions from the cloud and store them locally.

    Returns ``(accepted, skipped, error)``.
    """
    params = {"limit": min(limit, 200), "offset": 0}
    if since:
        params["since"] = since.isoformat()

    with httpx.Client(timeout=60) as client:
        try:
            r = client.get(f"{base}/v1/sessions", headers=headers, params=params)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            return 0, 0, _explain_http(e)
        except Exception as e:
            return 0, 0, _explain_error(e, base)

        data = r.json()
        cloud_sessions = data.get("sessions", [])
        if not cloud_sessions:
            return 0, 0, None

        accepted = 0
        skipped = 0
        for s in cloud_sessions:
            try:
                detail_r = client.get(
                    f"{base}/v1/sessions/{s['id']}",
                    headers=headers,
                    timeout=30,
                )
                if not detail_r.is_success:
                    skipped += 1
                    log(f"  [yellow]skipped {s['id'][:12]}… ({detail_r.status_code})[/yellow]")
                    continue
                detail = detail_r.json()
                result = _store_cloud_session_locally(
                    detail.get("session", s),
                    detail.get("messages", []),
                )
                if result:
                    accepted += 1
                else:
                    skipped += 1
            except Exception as e:
                skipped += 1
                log(f"  [yellow]error pulling {s.get('id', '?')[:12]}…: {e}[/yellow]")

    return accepted, skipped, None


@cloud.command("pull")
@click.option("--limit", default=100, help="Max sessions to pull per run")
@click.option("--batch", default=10, help="Concurrent session detail fetches")
@click.option("--dry-run", is_flag=True, help="Show which sessions would be pulled. No writes.")
def pull(limit: int, batch: int, dry_run: bool):
    """Pull sessions from Spooling Cloud into the local database.

    Reads the last-pull watermark from ``~/.config/spooling/cloud.json``
    and fetches sessions synced since then. Combine with ``spooling push``
    for a full bidirectional sync.
    """
    headers = _auth_headers()
    base = _api_base()
    _preflight(base)

    cfg = _load_config()
    last = cfg.get("last_pull_at")
    watermark: datetime | None = datetime.fromisoformat(last) if last else None

    if watermark:
        console.print(f"[dim]Last pull: {watermark.strftime('%Y-%m-%d %H:%M:%S UTC')}[/dim]")

    # First fetch the list to show the preview.
    params = {"limit": min(limit, 200), "offset": 0}
    if watermark:
        params["since"] = watermark.isoformat()

    try:
        r = httpx.get(f"{base}/v1/sessions", headers=headers, params=params, timeout=30)
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        console.print(f"[red]{_explain_http(e)}[/red]")
        return
    except Exception as e:
        console.print(f"[red]{_explain_error(e, base)}[/red]")
        return

    data = r.json()
    cloud_sessions = data.get("sessions", [])
    if not cloud_sessions:
        console.print("[yellow]No new cloud sessions to pull.[/yellow]")
        return

    if dry_run:
        console.print(
            f"[dim]Dry run: {len(cloud_sessions)} session(s) would be "
            f"pulled from {base}[/dim]"
        )
        for s in cloud_sessions[:20]:
            title = (s.get("title") or "(untitled)")[:60]
            by = s.get("pushed_by_name") or s.get("pushed_by_email") or "?"
            console.print(
                f"  [cyan]{s.get('project') or '-'}[/cyan]  {title}  "
                f"[dim](by {by})[/dim]"
            )
        if len(cloud_sessions) > 20:
            console.print(f"  ... and {len(cloud_sessions) - 20} more")
        return

    accepted, skipped, err = _pull_sessions(limit, batch, base, headers, watermark, console.print)
    if err:
        console.print(f"[red]{err}[/red]")
        return

    # Advance watermark
    new_watermark = datetime.now(timezone.utc)
    cfg = _load_config()
    cfg["last_pull_at"] = new_watermark.isoformat()
    _save_config(cfg)

    console.print(
        f"[green]Done.[/green] {accepted} session(s) pulled from {base}"
        + (f" ([yellow]{skipped} skipped[/yellow])" if skipped else "")
    )


@cloud.command("sync")
@click.option("--limit", default=100, help="Max sessions per direction")
@click.option("--batch", default=20, help="Sessions per request")
@click.option(
    "--project", default=None,
    help="Only sync sessions whose project matches exactly.",
)
@click.option(
    "--cwd", "cwd_substr", default=None,
    help="Only sync sessions whose cwd contains this substring.",
)
@click.option(
    "--title", "title_substr", default=None,
    help="Only sync sessions whose title contains this substring.",
)
@click.option("--dry-run", is_flag=True, help="Show what would be synced. No network writes.")
@click.option(
    "--no-redact", "no_redact", is_flag=True,
    help="Skip the client-side secret redactor.",
)
def sync(limit: int, batch: int, project: str | None, cwd_substr: str | None, title_substr: str | None, dry_run: bool, no_redact: bool):
    """Bidirectional sync: push local sessions up, then pull cloud sessions down.

    Runs ``spooling push`` first, then ``spooling pull``, so after this
    command completes the local DB and the cloud workspace have the same
    sessions (subject to filter scoping).
    """
    headers = _auth_headers()
    base = _api_base()
    _preflight(base)

    # Phase 1: Push local → cloud
    console.print("[bold]Phase 1: Push local → cloud[/bold]")
    local_sessions = _collect_sessions(
        limit=limit,
        since=None,
        project=project,
        cwd_substr=cwd_substr,
        title_substr=title_substr,
    )
    if not local_sessions:
        console.print("  [yellow]No local sessions to push.[/yellow]")
    else:
        if not no_redact:
            total_redactions = 0
            for s in local_sessions:
                _, n = redact_messages(s.get("messages") or [])
                total_redactions += n
            if total_redactions:
                console.print(f"  [dim]Redacted {total_redactions} secret(s) before push.[/dim]")

        if dry_run:
            console.print(f"  [dim]Dry run: {len(local_sessions)} session(s) would be pushed[/dim]")
        else:
            pushed, rejected, err = _push_batches(local_sessions, batch, base, headers, console.print)
            if err:
                console.print(f"  [red]{err}[/red]")
            else:
                note = f" ([yellow]{rejected} rejected[/yellow])" if rejected else ""
                console.print(f"  [green]Pushed[/green] {pushed} session(s){note}")

    # Phase 2: Pull cloud → local
    console.print("[bold]Phase 2: Pull cloud → local[/bold]")
    cfg = _load_config()
    last = cfg.get("last_pull_at")
    watermark: datetime | None = datetime.fromisoformat(last) if last else None

    params = {"limit": min(limit, 200), "offset": 0}
    if watermark:
        params["since"] = watermark.isoformat()

    try:
        r = httpx.get(f"{base}/v1/sessions", headers=headers, params=params, timeout=30)
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        console.print(f"  [red]{_explain_http(e)}[/red]")
        return
    except Exception as e:
        console.print(f"  [red]{_explain_error(e, base)}[/red]")
        return

    data = r.json()
    cloud_sessions = data.get("sessions", [])
    if not cloud_sessions:
        console.print("  [yellow]No new cloud sessions to pull.[/yellow]")
    else:
        if dry_run:
            console.print(f"  [dim]Dry run: {len(cloud_sessions)} session(s) would be pulled[/dim]")
            for s in cloud_sessions[:10]:
                title = (s.get("title") or "(untitled)")[:60]
                by = s.get("pushed_by_name") or s.get("pushed_by_email") or "?"
                console.print(f"    [cyan]{s.get('project') or '-'}[/cyan]  {title}  [dim](by {by})[/dim]")
        else:
            accepted, skipped, err = _pull_sessions(limit, batch, base, headers, watermark, lambda msg: console.print(f"  {msg}"))
            if err:
                console.print(f"  [red]{err}[/red]")
            else:
                new_watermark = datetime.now(timezone.utc)
                cfg = _load_config()
                cfg["last_pull_at"] = new_watermark.isoformat()
                _save_config(cfg)
                skip_note = f" ([yellow]{skipped} skipped[/yellow])" if skipped else ""
                console.print(f"  [green]Pulled[/green] {accepted} session(s){skip_note}")

    console.print("[bold green]Bidirectional sync complete.[/bold green]")


# --- Cloud helpers for --cloud mode on search / stats / mcp ------------------

def cloud_search(query: str, limit: int = 10, project: str | None = None) -> list[dict]:
    """Search Spooling Cloud via ILIKE. Returns list of result dicts."""
    headers = _auth_headers()
    base = _api_base()
    params: dict = {"q": query, "limit": limit}
    if project:
        params["project"] = project
    try:
        r = httpx.get(f"{base}/v1/search", headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return []
    sessions = data.get("sessions", [])
    return [
        {
            "content": f"{s.get('title') or '(untitled)'} — {s.get('project') or '?'}",
            "role": "system",
            "project": s.get("project"),
            "timestamp": s.get("started_at"),
            "session_id": s["id"],
            "similarity": 0.0,
            "title": s.get("title"),
            "cwd": None,
            "_source": "cloud",
        }
        for s in sessions
    ]


def cloud_stats() -> dict | None:
    """Fetch workspace-level stats from Spooling Cloud. Returns dict or None."""
    headers = _auth_headers()
    base = _api_base()
    try:
        r = httpx.get(f"{base}/v1/stats", headers=headers, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def _cloud_get(path: str, params: dict | None = None):
    """GET a Spooling Cloud endpoint; on any failure print a plain-English reason and exit 1."""
    headers = _auth_headers()
    base = _api_base()
    try:
        r = httpx.get(f"{base}{path}", headers=headers, params=params, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        _fail(_explain_error(e, base))


def cloud_tools(limit: int = 20) -> list[dict]:
    """Per-tool usage across the cloud workspace (GET /v1/tools)."""
    return _cloud_get("/v1/tools", {"limit": limit})


def cloud_agents() -> list[dict]:
    """Per-agent-type usage across the cloud workspace (GET /v1/stats/agent-subtypes)."""
    return _cloud_get("/v1/stats/agent-subtypes").get("agent_subtypes", [])
