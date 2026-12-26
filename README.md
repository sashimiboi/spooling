# Spooling

Local session tracker and semantic search for AI coding assistants.

Track your AI coding sessions across **Claude Code**, **OpenAI Codex CLI**, **GitHub Copilot**, **Cursor**, **Windsurf**, **Kiro**, **Google Antigravity**, and **opencode**, all in one place. Get usage stats, cost estimates, per-provider breakdowns, semantic search, to explore your history.

**Website:** [spooling.ai](https://spooling.ai)

---

## Prerequisites

- **Python 3.11+**
- **pipx** or **uv** (optional, alternative install methods)
- **Ollama** (optional, for free local LLM features) or an **Anthropic API key**

No Docker, no PostgreSQL, no Node.js required.

---

## How it works

**Three steps. Local by default.**

### 01 &nbsp; Install

```bash
# pip
pip install spooling

# pipx (recommended — keeps it isolated)
pipx install spooling

# uv
uv tool install spooling
```

### 02 &nbsp; Detect providers & sync

```bash
spooling init      # scan for available providers
spooling sync      # embed every session for semantic search
```

### 03 &nbsp; Search & explore

```bash
spooling search "that redis race condition"
spooling session list                      # find a session and its id
spooling session show ses_e6310bd1 -m      # read that session's full text
spooling stats
spooling mcp       # MCP server at http://127.0.0.1:3004/mcp
```

---

## Connect Spooling to your AI coding agent

`spooling mcp` exposes an MCP server at `http://127.0.0.1:3004/mcp` (HTTP streamable transport). Any MCP-speaking agent can connect to it and pull context from your local KB mid-conversation. The agent gets tools like `search_sessions` (find a session), `get_session` (read its full conversation by id), `get_stats`, and `list_traces`. See [Tools exposed](#tools-exposed) for the full list.

### Cursor / Windsurf / Codex / Antigravity

Edit your client's MCP config (usually `~/.cursor/mcp.json`, `~/.codeium/windsurf/mcp_config.json`, or the equivalent) and add:

```json
{
  "mcpServers": {
    "spooling": {
      "type": "http",
      "url": "http://127.0.0.1:3004/mcp"
    }
  }
}
```

Restart the client. The `spooling` server and its tools should appear in the MCP panel.

### Generic JSON-RPC smoke test

```bash
curl -s http://127.0.0.1:3004/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq
```

Should return the tools listed under [Tools exposed](#tools-exposed). If you get "connection refused", `spooling mcp` is not running, or something else is using port 3004. Find it with `lsof -i :3004`.

---

## CLI Usage

### `spooling init`

Check that the local database opens and show which AI coding tool providers are detected on your system. This scans the default paths for every supported provider (see [Supported Providers](#supported-providers)).

```bash
spooling init
```

### `spooling sync`

Parse and ingest sessions from all connected providers into the local database. Chunks and embeds message content for semantic search.

```bash
spooling sync                      # Full sync with embeddings
spooling sync --no-embed           # Skip embeddings (faster initial sync)
spooling sync -p cursor            # Sync only Cursor sessions
spooling sync -p codex             # Sync only Codex CLI sessions
spooling sync -p claude-code       # Sync only Claude Code sessions
```

### `spooling stats`

Show usage statistics - sessions, messages, tool calls, tokens, costs, broken down by project and day.

```bash
spooling stats             # Overview + last 7 days
spooling stats --week      # Weekly breakdown
spooling stats --days 30   # Last 30 days
```

### `spooling tools`, `spooling agents`, `spooling mcps`, `spooling traces`

See which tools, MCP servers and agents your sessions use. These read the spans stored by `spooling sync`, and use the same names as the web app (an agent is its subagent type, falling back to its span name; an MCP tool is named `mcp__<server>__<tool>`).

```bash
spooling tools                       # Top tools: uses, traces, errors, avg time
spooling tools -s read               # Tools whose name contains "read"
spooling tools --agent explore       # Tools called by the "explore" agent
spooling tools --mcp github          # Tools of MCP servers matching "github"

spooling mcps                        # Every MCP server used: tools, calls, traces, errors
spooling mcps spool                  # The tools of servers matching "spool"

spooling agents                      # Agents: runs, traces, tokens, cost
spooling agents -s expl              # Agents whose name contains "expl"
spooling agents --tool Bash          # Agents whose runs called Bash
spooling agents --mcp github         # Agents whose runs used a GitHub MCP tool

spooling traces                      # Latest traces, with the agents and MCP servers each used
spooling traces ses_10dd             # Search title, project, session id, trace id, agent or MCP server name
spooling traces --agent explore --tool Bash --mcp spool --days 30
```

Common options: `--days N`, `--project TEXT`, `--provider/-p NAME`, `--limit/-n N`, and `--json` for scripting.

Matching rules: `--agent` and `--tool` match the exact name, ignoring case, and can be repeated (matches any). `--mcp` and `--search/-s` match part of the name, ignoring case. When you combine different filters on `traces`, a trace must satisfy all of them.

`tools --agent` and `agents --tool/--mcp` look inside an agent's own runs. `traces --agent/--tool/--mcp` matches whole traces, like the Traces page.

`--cloud` on `tools`, `agents` and `mcps` shows workspace-wide totals from Spooling Cloud. The cloud endpoints only return the 100 most-used tools, so `--search` and `--mcp` filter those client-side, and `--days/--project/--provider/--agent/--tool` can't be combined with `--cloud`.

Agent data is only recorded for providers that expose subagents (currently Claude Code, via its `Agent` tool, previously called `Task`), so `spooling agents` is empty for other providers. MCP calls are recognised by the `mcp__<server>__<tool>` name Claude Code uses; tools from other clients that name MCP tools differently (for example `server_tool`) appear in `spooling tools` but not in `spooling mcps`.

After upgrading, `spooling sync` re-reads your Claude Code sessions once to pick up agents. To force a re-read of any provider's files at any time, run `spooling sync --reparse` (optionally with `-p claude-code`).

Agent runs show duration and the prompt that started them. Their own tokens, cost and tool calls are not attributed yet, because Claude Code writes subagent activity to separate transcript files that Spooling does not read yet.

### `spooling search <query>`

Semantic search across all your session history using natural language. Each result shows the session title **and its session id**, so you can open it with `spooling session show`.

```bash
spooling search "snowflake connector"
spooling search "authentication bug" -n 5
spooling search "database migration" -p myproject
spooling search ses_e6310bd1                # a session id (or prefix) matches that session first
spooling search "login issue" --cloud       # search your cloud workspace instead
```

Session ids work in the query: a full id, a prefix such as `ses_e6310bd1`, or a UUID/hex prefix of 8+ characters. The matching session is ranked first and labelled `(id match)`. `--cloud` search is matched by the server, so ids are shown but not ranked first.

Options:
- `-n, --limit` - Number of results (default: 10)
- `-p, --project` - Filter by exact project name (see `spooling session list`)
- `--cloud` - Search the cloud workspace instead of the local database

### `spooling arch`

Track and export **versioned architecture diagrams** per project (nodes/edges with provider/resource metadata: AWS/Azure/GCP/OCI/K8s). Snapshots can be linked to a session/commit so you can diff what changed.

```bash
# record a version from a graph JSON (nodes/edges)
spooling arch record -p myproj --file graph.json --note "added queue"

spooling arch list -p myproj
spooling arch show -p myproj
spooling arch diff -p myproj                 # latest vs previous
spooling arch export -p myproj --format svg -o arch.svg   # dot|svg|png|jpg
```

`export` renders with Graphviz (`dot` must be installed). For cloud-provider icons use `pip install "spooling[arch]"` (mingrammer/diagrams). MCP tools `get_architecture` / `record_architecture` / `diff_architecture` let connected agents read/update the diagram mid-session. Cloud (app.spooling.ai) stores & visualizes synced versions.

### `spooling session`

List sessions and read one back by id.

```bash
spooling session list                         # newest first, with full session ids
spooling session list --title login -n 10     # filter by title substring
spooling session list --id e6310bd1           # filter by id substring
spooling session list --project myproject --cwd ~/code

spooling session show ses_e6310bd1            # summary: model, tokens, cost, tools used
spooling session show ses_e6310bd1 -m         # plus the full conversation text
spooling session show ses_e6310bd1 -m --max-chars 300   # truncate each message
spooling session list --summaries             # show each session's summary instead of its title
```

`spooling session <id> -m` is shorthand for `spooling session show <id> -m`. `session show` accepts a full session id or any unique prefix. If a prefix matches several sessions, it lists them and exits so you can pick one.

### `spooling summarize`

Write a short summary for sessions that don't have one. Summaries show up in `session show`, `session list --summaries`, and the MCP `get_session` tool. They are local-only; `spooling push` does not send them.

Some providers already supply a summary (Claude Code writes `summary` records). Those are used as-is and never overwritten unless you pass `--force`. For everything else, `summarize` calls a model you choose. Transcripts are secret-redacted before they are sent.

| Backend | Use it for | Credentials |
| --- | --- | --- |
| `openai` (default) | Any OpenAI-compatible endpoint: local [Ollama](https://ollama.com), OpenAI, OpenRouter, vLLM, LiteLLM | none for local; `SPOOLING_SUMMARY_API_KEY` for hosted |
| `anthropic` | The Anthropic API | `ANTHROPIC_API_KEY` |
| `bedrock` | AWS Bedrock (Converse API). Uses `boto3`, which Spooling already installs | `AWS_BEARER_TOKEN_BEDROCK` (Bedrock API key; needs a recent `boto3`) or any normal AWS credentials, plus `AWS_REGION` |
| `claude-code` | Reuse your Claude Code login (runs `claude -p`), here or on another machine with `--ssh` | whatever Claude Code is signed in with |
| `opencode` | Reuse opencode's providers (runs `opencode run`), here or over `--ssh` | whatever opencode is configured with |

The default is a local Ollama daemon, so nothing leaves your machine. Any other backend sends redacted transcripts to a third party, so Spooling asks for confirmation first (skip with `--yes`).

```bash
spooling summarize --dry-run                  # see what would be summarized; calls no model
spooling summarize -n 10 --days 7             # the 10 newest sessions from the last week
spooling summarize ses_e6310bd1 --force       # (re)summarize one session

spooling summarize --base-url https://api.openai.com/v1 --model gpt-4o-mini
spooling summarize --backend anthropic        # defaults to claude-haiku-4-5
spooling summarize --backend bedrock --region us-east-2 \
  --model us.anthropic.claude-haiku-4-5-20251001-v1:0

spooling summarize --backend claude-code                  # uses your Claude Code login
spooling summarize --backend claude-code --ssh my-other-mac
spooling summarize --backend opencode --model amazon-bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
```

- `-p, --project`, `--provider`, `-d, --days`, `-n, --limit` - choose which sessions
- `--min-messages` - skip very short sessions (default 4)
- `--backend` - `openai`, `anthropic`, `bedrock`, `claude-code` or `opencode` (or set `SPOOLING_SUMMARY_BACKEND`)
- `--model` - model name or id (or set `SPOOLING_SUMMARY_MODEL`). Defaults to `qwen2.5:7b` for `openai` and `claude-haiku-4-5` for `anthropic`; `bedrock` requires one, because Bedrock ids differ by region and account (use an inference profile id such as `us.anthropic.claude-haiku-4-5-20251001-v1:0`)
- `--base-url` - endpoint for the `openai` backend (or `SPOOLING_SUMMARY_BASE_URL`; default `http://localhost:11434/v1`)
- `--region` - AWS region for `bedrock` (default `AWS_REGION`)
- `--ssh HOST` - run the `claude-code` or `opencode` backend on another machine over SSH (for example a Mac where Claude Code is signed in). Needs key-based SSH login; the redacted transcript is piped over the connection
- `--cli-cmd` - the command to run if it isn't on `PATH`, such as `~/.local/bin/claude`. With `--ssh`, this is the path on the remote machine
- `--force` - regenerate even if a summary exists
- `-y, --yes` - don't ask before sending text to a non-local endpoint

#### Summarize one session

Name the session by its id (or any unique prefix) and pick the backend:

```bash
spooling session list --title login            # find the id first
spooling summarize ses_e6310bd1 --backend claude-code
spooling summarize ses_e6310bd1 --backend claude-code --ssh my-other-mac
spooling session show ses_e6310bd1             # read it back
```

- If the session already has a summary, nothing runs. Add `--force` to replace it, including a summary the provider wrote.
- Naming a session skips the `--min-messages` filter, so short sessions work too. You can name several: `spooling summarize ID1 ID2 --backend claude-code`.
- `--dry-run` shows what would run without calling a model, and `-y` skips the confirmation prompt.
- To avoid typing the backend each time, `export SPOOLING_SUMMARY_BACKEND=claude-code`. There is no environment variable for `--ssh`.

#### Using Claude Code or opencode

The `claude-code` and `opencode` backends run the agent's headless mode and send the prompt on stdin, so there is no API key to set up: they use whatever login the agent already has. Both send the redacted transcript to that agent's provider, so Spooling asks for confirmation first.

- Leave `--model` off to use the agent's default model. For opencode, the model is `provider/model`, and your configured default may be an old model id, so pass one explicitly if you see an error.
- With `--ssh`, the agent runs from `/tmp` on the remote machine, so it doesn't pick up a project's rules. SSH runs non-interactively and often skips your shell profile, so if you get "not found", use `--cli-cmd` with the full path.
- `claude -p` records each run as a session in that machine's Claude Code history. They are tagged with a `spooling-summary:` prefix, and `spooling summarize` skips them. The opencode backend deletes its run's session automatically.

The run stops early on errors that would repeat for every session (bad credentials, an unreachable server, an unknown model). A summary Spooling generated is refreshed on the next run once the session has grown; `session show` tells you when that is the case.

### `spooling optimize`

Compact the local database. Removes duplicated tool-call rows left by older versions (before 0.2.6), truncates oversized previews, embeds any messages missing from search, and runs `VACUUM`. A backup is written next to the database first, and it is safe to re-run. `spooling sync` prints a hint when it finds duplicates.

```bash
spooling optimize
spooling optimize --no-backup --no-vacuum --no-embed   # skip individual steps
```

### `spooling watch`

Watch all connected provider directories for new session data and auto-sync in real time.

```bash
spooling watch
```

### `spooling serve`

Start the API server.

```bash
spooling serve                    # Default: http://127.0.0.1:3002
spooling serve --port 8080        # Custom port
spooling serve --host 0.0.0.0     # Bind to all interfaces
```

### `spooling mcp`

Start the Spooling MCP server on its own. Defaults to streamable-HTTP at
`http://127.0.0.1:3004/mcp`, which any MCP-compatible agent can connect to
by URL.

```bash
spooling mcp              # streamable-HTTP at http://127.0.0.1:3004/mcp (default)
spooling mcp --stdio      # stdio transport, for stdio-only clients
```

### `spooling tunnel`

Create a Cloudflare quick tunnel (no account required) to expose your local MCP server to the internet. Requires [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (auto-downloaded if missing).

```bash
spooling token generate            # create a tunnel token (once)
spooling mcp                       # start MCP server (enforces token if set)
spooling tunnel                    # expose Spooling MCP (port 3004, default)
spooling tunnel --port 8090        # expose a custom local port
```

Options:
- `-p, --port` - Local port to expose (default: 3004)
- `-n, --name` - Label for display purposes

When a tunnel token is configured, the MCP server requires this header on every request:

```http
Authorization: Bearer <tunnel-token>
```

(`spooling token show` prints the token. Source: `SPOOLING_MCP_TOKEN` or `~/.config/spooling/tunnel.json`. Restart `spooling mcp` after `token generate`/`rotate`.)

When the tunnel is ready, Spooling prints the URL and a ready-to-paste MCP config snippet (including the auth header when a token exists):

```json
{"mcpServers": {"spooling": {"type": "http", "url": "https://<random>.trycloudflare.com/mcp", "headers": {"Authorization": "Bearer sk_..."}}}}
```

This tunnel token is only for the local MCP tunnel. It is separate from your Spooling Cloud API key (`SPOOLING_KEY` / `spooling login`).

Install `cloudflared` manually if you prefer:

```bash
# macOS
brew install cloudflared

# Linux
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 \
  -o /usr/local/bin/cloudflared && chmod +x /usr/local/bin/cloudflared

# Windows
winget install cloudflare.cloudflared
```

### `spooling cost`

Detailed cost tracking and spend analysis. All subcommands read from the local database — no network calls.

```bash
spooling cost overview                          # Total spend: input/output/cache breakdown
spooling cost overview --provider cursor        # Filter to one provider
spooling cost overview --days 7                 # Last 7 days only

spooling cost breakdown                         # Cost by provider (default)
spooling cost breakdown --by model              # Cost by model
spooling cost breakdown --by project            # Cost by project
spooling cost breakdown --by model --days 30    # Model breakdown, last 30 days

spooling cost daily                             # Daily trend (last 30 days)
spooling cost daily --days 14                   # Last 14 days
spooling cost daily --provider codex            # Filter by provider

spooling cost monthly                           # Monthly trend (last 12 months)
spooling cost monthly --months 6                # Last 6 months

spooling cost session <session-id>              # Detailed cost for a single session

spooling cost recalc                            # Dry-run: re-price all sessions against current rates
spooling cost recalc --apply                    # Actually persist the repriced values
spooling cost recalc --session <id> --apply     # Reprice one session
spooling cost recalc --provider cursor --apply  # Reprice all sessions for a provider
```

### `spooling eval`

Run LLM-as-judge rubrics against your session traces.

```bash
spooling eval list                              # List all configured rubrics
spooling eval run --rubric <id> --trace <id>    # Score one trace
spooling eval run --rubric <id> --days 7        # Batch-score traces from the last 7 days
```

### `spooling experiment`

Create and run experiments — a set of test cases evaluated by one or more LLM judges (Pydantic Evals).

```bash
spooling experiment list                        # List all experiments
spooling experiment create --file spec.json     # Register an experiment from a JSON spec
spooling experiment run --id <experiment-id>    # Run an experiment and persist the report
spooling experiment show --run <run-id>         # Show the results of a past run
```

### `spooling otel`

Ingest OpenTelemetry span exports from external sources into Spooling. OTLP/JSON import needs the optional mapper extra: `pip install "spooling[otel-mappers]"`.

```bash
spooling otel ingest --file spans.json                         # Ingest an OTLP JSON export
spooling otel ingest --file spans.json --provider my-agent     # Tag with a custom provider id
spooling otel ingest --file spans.json --project myproject     # Tag with a project name
```

### `spooling pricing`

Manage the LiteLLM-backed model pricing table used for cost calculations.

```bash
spooling pricing show                           # Show cache status and source info
spooling pricing show claude-sonnet-4-5         # Show per-component rates for a model ($/Mtok)
spooling pricing refresh                        # Force-fetch latest rates into ~/.spool/model_prices.json
```

---

## Spooling Cloud (optional)

By default Spooling stays 100% local. If you also want your sessions in the
hosted workspace at [spooling.ai](https://spooling.ai) (so teammates can
search the same pool, or you can chat with sessions from any browser),
the CLI ships with a `spooling cloud` subcommand.

### One-time setup

1. Sign in from the terminal:

   ```bash
   spooling login
   ```

   This opens your browser with a short code (for example `BCDF-GHJK`). Check the code, pick the workspace the
   sessions should go to, and click Approve. The API key is generated on your machine and only its hash is sent to
   Spooling, so there is nothing to copy and paste. It is stored at `~/.config/spooling/cloud.json` with `0600`
   perms. Use `--no-browser` to just print the link (SSH sessions, containers).

   Prefer to manage keys yourself? Mint one at `app.spooling.ai/settings` and run
   `spooling cloud login --key sk_live_...`. You can override the API base with `--api-url` or the
   `SPOOLING_CLOUD_URL` env var (default: `https://api.spooling.ai`).

### Push once

Send the most recent local sessions up to the cloud:

```bash
spooling push                 # syncs local sessions first, then pushes 100 in batches of 20
spooling push --limit 500     # bigger backfill
spooling push --no-sync       # push only what is already in the local database
spooling push --dry-run       # show what would be pushed
```

`push` ingests new provider sessions into the local database before uploading, so you don't need to run `spooling sync` first. The server upserts by session id, so re-running is safe.

#### When a Free workspace is full

The Free plan caps each workspace (200 sessions, 25,000 messages, 5,000 traces). When a push would go past a cap the server answers
`402`, and `spooling push` stops with a clear message and a non-zero exit code:

```
Free plan limit reached: this workspace can't take more on the Free plan.
  The Free plan allows 200 sessions per workspace. Delete old ones with `spooling cloud delete`, or upgrade at https://app.spooling.ai/settings?tab=billing
  Nothing already pushed was removed; the rest of this push was not sent.
```

Nothing you have already pushed is removed, and sessions already in the workspace can still be updated by a batch that adds no new
ones. Free space with `spooling cloud delete`, or upgrade from the link. `spooling cloud watch` shows the message once and then a
short "still at the Free plan limit" line each cycle, and carries on automatically once there is room.

### Push only some sessions, or to a specific team

**Which team gets the sessions** is decided by the API key you are logged in with. Each key belongs to one workspace (personal or a team), and `spooling push` sends to that workspace. Mint a key for the team in the app, then log in with it:

```bash
spooling cloud teams                         # every workspace (personal + teams) your account belongs to
spooling cloud whoami                        # the account and workspace this CLI pushes to
spooling cloud login --key sk_<team-key>     # replaces the stored key; later pushes go to this team
```

`spooling cloud teams` marks the workspace your current key pushes to with `<- this key`, and shows your role, the number of members and the plan for each. `spooling cloud status` also prints the workspace name now. `teams` and `whoami` take `--json` for scripting.

To push to a different team, log in with that team's key. Only one key is stored at a time, so check `spooling cloud whoami` before a push if you work with several teams. These commands need a server that supports `/v1/me`; against an older one they say so and `spooling cloud status` still works.

**Which sessions go up.** With no filters, `spooling push` sends the most recent `--limit` sessions from every project on the machine. Use these to send only some of them. Filters combine with AND:

| Option | Matches |
|---|---|
| `--project NAME` | Sessions whose project name is exactly `NAME` (find names with `spooling cost breakdown --by project`) |
| `--cwd TEXT` | Sessions whose working directory contains `TEXT` (case-insensitive) |
| `--title TEXT` | Sessions whose title contains `TEXT` (case-insensitive). Useful when an agent was launched from your home directory, so every session shares a generic working directory, but the project name is in the title |

```bash
spooling cloud login --key sk_<team-key>
spooling push --cwd toebox --dry-run     # preview what would be sent; nothing is uploaded
spooling push --cwd toebox               # send only sessions from the toebox directory
spooling push --project my-app --limit 200
spooling push --title islet              # sessions with "islet" in the title
```

**Share the same sessions with more than one team.** Add `--copy` to write the sessions into the workspace you are logged into as fresh rows, even if they were already pushed to another workspace. Re-running is safe:

```bash
spooling cloud login --key sk_<other-team-key>
spooling push --cwd toebox --copy
```

**Include trace data.** Add `--with-spans` to also push each session's trace and spans (per-LLM-call usage, cost, tool calls, MCP calls and agent runs). The Traces page in the app, its agent, tool and MCP filters, and `spooling agents --cloud` / `spooling mcps --cloud` all rely on it. `--with-spans` can't be combined with `--copy` yet.

**Redaction (defense in depth).** Common secrets (cloud/AWS keys, GitHub/OpenAI/Anthropic/Stripe tokens, PEM private keys, and sensitive `KEY=VALUE` lines) are redacted on your machine before upload. Spooling Cloud also scrubs common secret patterns on ingest (covers `--no-redact`, old CLIs, and raw API calls). Redaction is pattern-based and best-effort—don't put secrets in prompts. Applies to message content, titles/paths, and trace/span tool data.

`spooling cloud watch` has no filters: it keeps pushing every new or updated session to the workspace you are logged into. Use filtered `spooling push` runs when you need to keep some sessions out.

To bring sessions from the cloud back down, use `spooling cloud pull`, or `spooling cloud sync` for both directions.

### Trust / data safety notes

- `spooling doctor` shows what providers are detected and whether cloud login is configured.
- Sessions are only uploaded when you run push/watch-push/sync-to-cloud commands.
- Deletion/export: use `spooling cloud delete ...` for session-level deletion; use Spooling Cloud Settings for account export/delete.
- For team buyers: request DPA/retention/SSO/SCIM/audit-export status from hello@spooling.ai (some items are roadmap).

### Watch (continuous push)

Stream new and updated sessions to the cloud on a timer. Stop with
Ctrl+C.

```bash
spooling cloud watch                 # every 60s, 1000 sessions/cycle
spooling cloud watch --interval 30   # tighter cadence
spooling cloud watch --lookback 60   # widen the overlap window if you edit old sessions
```

What it does each cycle:

1. Reads `last_push_at` from `~/.config/spooling/cloud.json`.
2. Queries local sessions where `started_at >= last_push_at - lookback`
   (default lookback: 10 minutes, so messages appended to an in-progress
   session get re-uploaded).
3. POSTs to `/v1/sessions/batch` in chunks of `--batch` (default 20).
4. Advances `last_push_at` to the cycle start on success.

Cycles with no new work are silent. If a push fails the watermark is
not advanced, so the next cycle retries the same window.

### Cloud API endpoints (programmatic access)

The cloud API at `api.spooling.ai` uses `/v1/` endpoints. Requests require a Bearer token via the `Authorization` header:

```bash
# Stats
curl -s "https://api.spooling.ai/v1/stats" \
  -H "Authorization: Bearer $SPOOLING_KEY"

# Search (matches session titles and ids)
curl -s "https://api.spooling.ai/v1/search?q=migration&limit=10" \
  -H "Authorization: Bearer $SPOOLING_KEY"
```

**Important**: `app.spooling.ai` is the hosted web app. For API access, use `api.spooling.ai` directly.

### Status / logout

```bash
spooling cloud status   # show what is in the cloud + stored API base
spooling cloud logout   # remove the stored API key
```

### Auto-start at login (macOS)

Run `spooling cloud watch` as a launchd agent so it survives reboots:

```bash
cat > ~/Library/LaunchAgents/ai.spooling.cloud-watch.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
  <dict>
    <key>Label</key><string>ai.spooling.cloud-watch</string>
    <key>ProgramArguments</key>
    <array>
      <string>/usr/local/bin/spooling</string>
      <string>cloud</string>
      <string>watch</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>/tmp/spooling-cloud-watch.log</string>
    <key>StandardErrorPath</key><string>/tmp/spooling-cloud-watch.log</string>
  </dict>
</plist>
PLIST
launchctl load ~/Library/LaunchAgents/ai.spooling.cloud-watch.plist
```

(Adjust the `spooling` path with `which spooling` if it lives elsewhere.)

---

## MCP Endpoint

Spooling exposes an MCP server so any AI agent can query your session history
as a context source. The server runs over **streamable-HTTP** at
`http://127.0.0.1:3004/mcp` and is started with `spooling mcp`.

Drop this into your MCP client config (`~/.mcp.json`, Cursor,
Codex, or any other streamable-HTTP capable agent):

```json
{
  "mcpServers": {
    "spooling": {
      "url": "http://127.0.0.1:3004/mcp"
    }
  }
}
```

Or register it with an MCP client's config file.

### Tools exposed

| Tool | Purpose |
|------|---------|
| `list_traces` | Recent Spooling traces, filterable by provider/project |
| `get_trace` | Full detail for one trace: header, spans, eval scores |
| `search_sessions` | Semantic search over embedded session chunks. Results include `session_id`; a session id in the query matches that session first |
| `get_session` | Full detail for one session by id or unique prefix, including the conversation text (`include_messages`, `max_messages`, `max_chars`) |
| `get_stats` | Top-line stats: traces, tokens, cost, errors |
| `get_top_vendors` | Most-used external vendors by tool-call count |
| `list_evals` | Recent eval runs, optionally filtered by rubric |
| `list_rubrics` | All configured eval rubrics (LLM judges + function rubrics) |
| `run_eval` | Run a rubric against a trace and persist the result |

### Stdio (legacy clients)

For MCP clients that only speak stdio, run `spooling mcp --stdio` and register
it with the command-based form:

```json
{
  "mcpServers": {
    "spooling": {
      "command": "spooling",
      "args": ["mcp", "--stdio"]
    }
  }
}
```

---

## Architecture

```
spooling/
├── pyproject.toml           # Python package config
├── spooling/                # Python backend
│   ├── cli.py               # Click CLI
│   ├── config.py            # Configuration
│   ├── db.py                # SQLite connection (PostgreSQL shim)
│   ├── schema.py            # SQLite schema DDL
│   ├── providers/           # Provider plugins (codex, copilot, cursor, windsurf, ...)
│   ├── parser.py            # Session JSONL parser
│   ├── embeddings.py        # sentence-transformers (all-MiniLM-L6-v2)
│   ├── ingest.py            # Sync pipeline
│   ├── search.py            # Numpy cosine similarity search (+ session-id matching)
│   ├── sessions.py          # Session id lookup helpers
│   ├── optimize.py          # Database dedupe / compaction
│   ├── stats.py             # Usage statistics
│   ├── watcher.py           # File watcher (watchdog)
│   ├── agent.py             # Chat agent (Ollama + Anthropic)
│   ├── tunnel.py            # Cloudflare quick tunnel support
│   └── server.py            # FastAPI API server
```

### Stack

| Layer | Technology |
|-------|-----------|
| Database | SQLite (no external dependencies) |
| Embeddings | sentence-transformers / all-MiniLM-L6-v2 (local) |
| Search | numpy cosine similarity |
| Backend | Python, FastAPI, Click |
| Chat AI | Ollama (local) or Anthropic API |

### Ports

| Service | Port |
|---------|------|
| API Server | 3002 |
| MCP Server (streamable-HTTP) | 3004 |

---

## Environment Variables

All optional — defaults work out of the box.

| Variable | Default | Description |
|----------|---------|-------------|
| `SPOOLING_DB` | `~/.local/share/spooling/spooling.db` | Path to the SQLite database file (`%APPDATA%\spooling\spooling.db` on Windows) |
| `SPOOLING_EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | Sentence transformer model |
| `SPOOLING_UI_HOST` | `127.0.0.1` | API server host |
| `ANTHROPIC_API_KEY` | - | Anthropic API key (required for Anthropic-backed features) |

---

## Supported Providers

| Provider | Data Location | Format |
|----------|--------------|--------|
| **Claude Code** | `~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects`) | `<project>/<session-uuid>.jsonl` transcripts with per-message token usage, prompt-cache reads/writes, tool calls and git context |
| **JSONL Sessions** | `~/.sessions/projects/` | UUID-named JSONL files with conversation history, tool calls, git context |
| **OpenAI Codex CLI** | `~/.codex/sessions/` | `rollout-*.jsonl` files organized by date |
| **GitHub Copilot** | `~/Library/Application Support/Code/User/workspaceStorage/` | Chat session JSON from VS Code |
| **GitHub Copilot CLI** | `~/.copilot/session-state/` (or `$COPILOT_HOME`) | `<session>/events.jsonl` event logs |
| **Cursor** | `~/Library/Application Support/Cursor/User/workspaceStorage/` | Chat and composer sessions from SQLite, plus CLI `~/.cursor/projects/**/agent-transcripts/*.jsonl` |
| **Windsurf** | `~/Library/Application Support/Windsurf/User/workspaceStorage/` | Chat and Cascade sessions from SQLite |
| **Kiro** | `~/Library/Application Support/Kiro/User/workspaceStorage/` | AWS Kiro chat and agent sessions from SQLite |
| **Google Antigravity** | `~/Library/Application Support/Antigravity/User/workspaceStorage/` | Antigravity chat and agent sessions from SQLite |
| **opencode** | `~/.local/share/opencode/opencode.db` | sst/opencode SQLite database with session/message/part tables (Vercel AI SDK part shape) |
| **Cline** | `…/globalStorage/saoudrizwan.claude-dev/tasks/` (or `~/.cline/data/tasks`) | `api_conversation_history.json` per task |
| **Roo Code** | `…/globalStorage/rooveterinaryinc.roo-cline/tasks/` (or `~/.roo/data/tasks`) | `api_conversation_history.json` per task |
| **Continue** | `~/.continue/sessions/` (or `$CONTINUE_GLOBAL_DIR`) | `<session>.json` conversations |
| **Crush** | `~/.local/share/crush/` (or `$CRUSH_HOME`) | Per-project `crush.db` SQLite databases |
| **Goose** | `~/.local/share/goose/sessions/` (or `$GOOSE_HOME`) | `<session>.jsonl` message transcripts |
| **Zed** | `~/Library/Application Support/Zed/threads/threads.db` (Linux: `~/.local/share/zed`) | Agent threads (best-effort; zstd rows need `zstandard`) |
| **Hermes** | `~/.hermes/state.db` (or `$HERMES_HOME`) | SQLite `sessions` / `messages` tables |

Run `spooling init` to see which providers are detected on your system.

**Claude Code notes.** Sessions are detected automatically; there is nothing to connect. Cost is computed from each message's real token usage (including prompt-cache reads and writes) at the model's list price, so it reflects API-equivalent spend, not what a subscription plan charges. The project name is the session's working directory. To read transcripts from somewhere else, set `CLAUDE_CONFIG_DIR` or add `{"claude-code": "/path/to/projects"}` to `~/.config/spooling/paths.json`. Subagent transcripts (`<session>/subagents/agent-*.jsonl`) are ingested as their own sessions.

Nothing leaves your machine unless you opt in: Spooling Cloud (`spooling push`), a tunnel (`spooling tunnel`), or the Anthropic chat provider. `spooling pricing refresh` downloads public model prices but sends none of your data.

