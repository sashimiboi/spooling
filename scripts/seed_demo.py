#!/usr/bin/env python3
"""
Seed realistic-looking fake demo data into the Spooling Postgres DB.

Usage:
  SPOOLING_DB_URL=postgresql://... python3 seed_demo.py
  python3 seed_demo.py --reset   # drop and re-seed
"""

import argparse
import hashlib
import os
import random
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import psycopg2
import psycopg2.extras

DB_URL = os.environ.get("SPOOLING_DB_URL")
if not DB_URL:
    raise SystemExit(
        "Set SPOOLING_DB_URL, e.g. postgresql://spooling:$(aws ssm get-parameter "
        "--name /spooling/DB_PASSWORD --with-decryption --query Parameter.Value --output text)"
        "@<rds-host>:5432/spooling"
    )

DEMO_EMAIL    = "demo@spooling.ai"
DEMO_NAME     = "Demo User"
DEMO_WS_NAME  = "Demo Workspace"
DEMO_WS_SLUG  = "demo"

# ── Fake content pools ────────────────────────────────────────────────────────

PROJECTS = [
    "-Users-demo-projects-spooling-api",
    "-Users-demo-projects-next-dashboard",
    "-Users-demo-projects-data-pipeline",
    "-Users-demo-projects-ml-service",
    "-Users-demo-projects-cli-tools",
    "-Users-demo-projects-infra-scripts",
    "-Users-demo-projects-auth-service",
]

TITLES = [
    "Refactor session ingestion pipeline",
    "Fix token counting edge case",
    "Add Bedrock proxy support",
    "Implement workspace RLS policies",
    "Debug trace span ordering",
    "Migrate to SvelteKit 2",
    "Add cost breakdown by model",
    "Write unit tests for auth module",
    "Optimize DB indexes for traces query",
    "Build CSV export endpoint",
    "Set up CI/CD pipeline",
    "Add rate limiting middleware",
    "Implement semantic search",
    "Fix CORS headers on API",
    "Add dark mode to dashboard",
    "Refactor provider parsers",
    "Debug websocket reconnection",
    "Add pagination to sessions list",
    "Write migration for new schema",
    "Profile and fix slow queries",
    "Implement API key rotation",
    "Add OpenTelemetry instrumentation",
    "Build connector for Snowflake",
    "Fix memory leak in watcher",
    "Add retry logic to cloud push",
]

PROVIDERS = [
    ("claude-code",  "claude-sonnet-4-5",      0.003,  0.015),
    ("claude-code",  "claude-opus-4-5",         0.015,  0.075),
    ("cursor",       "gpt-4o",                  0.005,  0.015),
    ("cursor",       "claude-sonnet-3-5",        0.003,  0.015),
    ("copilot",      "gpt-4o",                  0.005,  0.015),
    ("opencode",     "claude-sonnet-4-5",        0.003,  0.015),
    ("windsurf",     "claude-sonnet-3-5",        0.003,  0.015),
]

TOOLS = [
    ("Bash",         "shell",   "shell"),
    ("Read",         "shell",   "filesystem"),
    ("Write",        "shell",   "filesystem"),
    ("Edit",         "shell",   "filesystem"),
    ("Glob",         "shell",   "filesystem"),
    ("Grep",         "shell",   "filesystem"),
    ("TodoWrite",    "shell",   "productivity"),
    ("WebSearch",    "shell",   "web"),
    ("GitStatus",    "shell",   "git"),
    ("GitCommit",    "shell",   "git"),
    ("GitDiff",      "shell",   "git"),
    ("ListFiles",    "shell",   "filesystem"),
    ("RunTests",     "shell",   "shell"),
    ("DockerBuild",  "shell",   "shell"),
]

BRANCHES = ["main", "dev", "feat/auth", "feat/traces", "fix/token-count",
            "chore/cleanup", "feat/export", "fix/rls-policy"]

USER_MESSAGES = [
    "Can you help me refactor this function to be more efficient?",
    "I'm getting a type error on line 47, can you fix it?",
    "Write a unit test for this module",
    "Explain what this code does",
    "Add error handling to this endpoint",
    "How do I optimize this SQL query?",
    "Can you add pagination to this list endpoint?",
    "Implement the TODO comments in this file",
    "What's causing this memory leak?",
    "Add logging to this service",
    "Can you help me debug this issue?",
    "Rewrite this in a more idiomatic way",
    "Add TypeScript types to these functions",
]

ASSISTANT_MESSAGES = [
    "I'll analyze the code and refactor it for better performance.",
    "Looking at the error, the issue is with the type mismatch. Let me fix that.",
    "I'll write comprehensive unit tests covering the main cases.",
    "This code implements a session management system with workspace isolation.",
    "I'll add proper error handling with appropriate HTTP status codes.",
    "The query can be optimized by adding an index on the workspace_id column.",
    "I'll implement cursor-based pagination for efficient large dataset handling.",
    "I'll implement each TODO comment systematically.",
    "The memory leak is caused by the event listener not being cleaned up.",
    "I'll add structured logging with appropriate log levels throughout.",
    "Let me trace through the execution to identify the root cause.",
    "I'll rewrite this using more idiomatic patterns with better readability.",
    "I'll add comprehensive TypeScript types with proper generics.",
]

# ── Helpers ───────────────────────────────────────────────────────────────────

def rng_ts(base: datetime, max_hours: float = 8.0) -> datetime:
    return base + timedelta(seconds=random.uniform(0, max_hours * 3600))

def rng_duration(min_s: float, max_s: float) -> int:
    return int(random.uniform(min_s, max_s) * 1000)

def cost_from_tokens(inp: int, out: int, in_rate: float, out_rate: float) -> float:
    return round(inp / 1_000_000 * in_rate + out / 1_000_000 * out_rate, 6)

def fake_path(project: str) -> str:
    paths = [
        "/src/lib/api.ts", "/src/routes/+page.svelte", "/backend/main.py",
        "/backend/models.py", "/tests/test_auth.py", "/scripts/migrate.py",
        "/src/components/DataTable.svelte", "/backend/routers/sessions.py",
    ]
    return paths[random.randint(0, len(paths) - 1)]

# ── Main seeder ───────────────────────────────────────────────────────────────

def seed(conn, reset: bool = False):
    cur = conn.cursor()
    now = datetime.now(timezone.utc)

    if reset:
        print("Resetting demo data...")
        cur.execute("DELETE FROM workspace_members WHERE user_id IN (SELECT id FROM users WHERE email = %s)", (DEMO_EMAIL,))
        cur.execute("DELETE FROM workspaces WHERE owner_id IN (SELECT id FROM users WHERE email = %s)", (DEMO_EMAIL,))
        cur.execute("DELETE FROM users WHERE email = %s", (DEMO_EMAIL,))
        conn.commit()
        print("Reset done.")

    # ── 1. User ───────────────────────────────────────────────────────────────
    cur.execute("SELECT id FROM users WHERE email = %s", (DEMO_EMAIL,))
    row = cur.fetchone()
    if row:
        user_id = row["id"]
        print(f"Demo user already exists: {user_id}")
    else:
        user_id = str(uuid.uuid4())
        cur.execute("""
            INSERT INTO users (id, email, name, email_verified_at, onboarded_at)
            VALUES (%s, %s, %s, now(), now())
        """, (user_id, DEMO_EMAIL, DEMO_NAME))
        print(f"Created demo user: {user_id}")

    # ── 2. Workspace ──────────────────────────────────────────────────────────
    cur.execute("SELECT id FROM workspaces WHERE slug = %s", (DEMO_WS_SLUG,))
    row = cur.fetchone()
    if row:
        ws_id = row["id"]
        print(f"Demo workspace already exists: {ws_id}")
    else:
        ws_id = str(uuid.uuid4())
        cur.execute("""
            INSERT INTO workspaces (id, name, slug, kind, owner_id)
            VALUES (%s, %s, %s, 'personal', %s)
        """, (ws_id, DEMO_WS_NAME, DEMO_WS_SLUG, user_id))
        cur.execute("""
            INSERT INTO workspace_members (workspace_id, user_id, role)
            VALUES (%s, %s, 'owner')
            ON CONFLICT DO NOTHING
        """, (ws_id, user_id))
        print(f"Created demo workspace: {ws_id}")

    conn.commit()

    # ── 3. Sessions + messages + traces + spans ───────────────────────────────
    cur.execute("SELECT COUNT(*) AS c FROM cloud_sessions WHERE workspace_id = %s", (ws_id,))
    existing = cur.fetchone()["c"]
    if existing > 0:
        print(f"Demo workspace already has {existing} sessions. Use --reset to re-seed.")
        return

    print("Seeding sessions...")
    total_sessions = 0
    total_messages = 0
    total_traces   = 0
    total_spans    = 0

    # Spread over last 90 days
    for day_offset in range(90, 0, -1):
        day_base = now - timedelta(days=day_offset)
        # 0-4 sessions per day, more recent days busier
        recency_weight = 1 + (90 - day_offset) / 30
        n_sessions = random.choices([0, 1, 2, 3, 4], weights=[3, 4, 4, 3, 2 * recency_weight])[0]

        for _ in range(n_sessions):
            provider_id, model, in_rate, out_rate = random.choice(PROVIDERS)
            project = random.choice(PROJECTS)
            title = random.choice(TITLES)
            branch = random.choice(BRANCHES)
            session_id = str(uuid.uuid4())

            started_at = rng_ts(day_base, 10)
            n_turns = random.randint(3, 25)
            duration_s = n_turns * random.uniform(30, 180)
            ended_at = started_at + timedelta(seconds=duration_s)

            n_tools = random.randint(0, n_turns * 3)
            input_tokens  = random.randint(500,  8000) * n_turns
            output_tokens = random.randint(200,  2000) * n_turns
            cost = cost_from_tokens(input_tokens, output_tokens, in_rate, out_rate)

            cwd = f"/Users/demo/projects/{project.replace('-Users-demo-projects-', '')}"

            cur.execute("""
                INSERT INTO cloud_sessions
                  (id, user_id, workspace_id, provider_id, project, title, cwd,
                   started_at, ended_at, message_count, tool_call_count,
                   input_tokens, output_tokens, estimated_cost_usd, model)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (session_id, user_id, ws_id, provider_id, project, title, cwd,
                  started_at, ended_at, n_turns * 2, n_tools,
                  input_tokens, output_tokens, cost, model))
            total_sessions += 1

            # Messages
            for seq in range(n_turns * 2):
                role = "user" if seq % 2 == 0 else "assistant"
                content = random.choice(USER_MESSAGES if role == "user" else ASSISTANT_MESSAGES)
                ts = started_at + timedelta(seconds=seq * duration_s / (n_turns * 2))
                cur.execute("""
                    INSERT INTO cloud_messages
                      (session_id, user_id, role, content, sequence, timestamp)
                    VALUES (%s,%s,%s,%s,%s,%s)
                """, (session_id, user_id, role, content, seq, ts))
                total_messages += 1

            # Traces (not every session has one — ~70% do)
            if random.random() < 0.70:
                trace_id = f"trace-{session_id}"
                tool_picks = random.sample(TOOLS, min(len(TOOLS), random.randint(2, 8)))
                n_llm   = n_turns
                n_tool  = n_tools
                n_agent = random.randint(1, 3)
                top_vendors = {}

                cur.execute("""
                    INSERT INTO cloud_traces
                      (id, workspace_id, user_id, session_id, provider_id, project, title,
                       started_at, ended_at, duration_ms, span_count, agent_count,
                       tool_count, llm_count, error_count,
                       total_input_tokens, total_output_tokens,
                       total_cache_read_tokens, total_cache_write_tokens,
                       total_cost_usd, cwd, git_branch, model, vendor_count, top_vendors)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (
                    trace_id, ws_id, user_id, session_id, provider_id, project, title,
                    started_at, ended_at,
                    int(duration_s * 1000),
                    1 + n_agent + n_llm + n_tool,
                    n_agent, n_tool, n_llm,
                    random.randint(0, 2),
                    input_tokens, output_tokens,
                    int(input_tokens * 0.3), int(input_tokens * 0.1),
                    cost, cwd, branch, model,
                    len(set(v for _, _, v in tool_picks)),
                    psycopg2.extras.Json([{"vendor": v, "uses": random.randint(1, 20)}
                                          for _, _, v in set((t[1], t[2], t[2]) for t in tool_picks)]),
                ))
                total_traces += 1

                # Root session span
                seq = 0
                root_span_id = f"span-root-{session_id}"
                cur.execute("""
                    INSERT INTO cloud_spans
                      (id, trace_id, workspace_id, parent_id, kind, name, status,
                       started_at, ended_at, duration_ms, depth, sequence,
                       input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                       cost_usd, model)
                    VALUES (%s,%s,%s,NULL,'session',%s,'ok',%s,%s,%s,0,%s,%s,%s,%s,%s,%s,%s)
                """, (root_span_id, trace_id, ws_id, title,
                      started_at, ended_at, int(duration_s * 1000), seq,
                      input_tokens, output_tokens,
                      int(input_tokens * 0.3), int(input_tokens * 0.1),
                      cost, model))
                seq += 1
                total_spans += 1

                # Agent spans
                agent_span_ids = []
                for ai in range(n_agent):
                    agent_span_id = f"span-agent-{session_id}-{ai}"
                    agent_start = started_at + timedelta(seconds=ai * duration_s / n_agent)
                    agent_end   = agent_start + timedelta(seconds=duration_s / n_agent)
                    agent_in    = input_tokens // n_agent
                    agent_out   = output_tokens // n_agent
                    agent_cost  = cost_from_tokens(agent_in, agent_out, in_rate, out_rate)
                    cur.execute("""
                        INSERT INTO cloud_spans
                          (id, trace_id, workspace_id, parent_id, kind, name, status,
                           started_at, ended_at, duration_ms, depth, sequence,
                           input_tokens, output_tokens, cost_usd, model, agent_type)
                        VALUES (%s,%s,%s,%s,'agent',%s,'ok',%s,%s,%s,1,%s,%s,%s,%s,%s,%s)
                    """, (agent_span_id, trace_id, ws_id, root_span_id,
                          f"Agent {ai+1}", agent_start, agent_end,
                          int((agent_end - agent_start).total_seconds() * 1000), seq,
                          agent_in, agent_out, agent_cost, model, "coding"))
                    seq += 1
                    total_spans += 1
                    agent_span_ids.append((agent_span_id, agent_start, agent_end))

                # LLM call spans
                for li in range(n_llm):
                    parent_id = random.choice(agent_span_ids)[0] if agent_span_ids else root_span_id
                    llm_start = started_at + timedelta(seconds=li * duration_s / n_llm)
                    llm_end   = llm_start + timedelta(seconds=random.uniform(1, 15))
                    llm_in    = random.randint(500, 4000)
                    llm_out   = random.randint(200, 1500)
                    llm_cost  = cost_from_tokens(llm_in, llm_out, in_rate, out_rate)
                    cur.execute("""
                        INSERT INTO cloud_spans
                          (id, trace_id, workspace_id, parent_id, kind, name, status,
                           started_at, ended_at, duration_ms, depth, sequence,
                           input_tokens, output_tokens, cost_usd, model)
                        VALUES (%s,%s,%s,%s,'llm_call',%s,'ok',%s,%s,%s,2,%s,%s,%s,%s,%s)
                    """, (f"span-llm-{session_id}-{li}", trace_id, ws_id, parent_id,
                          model, llm_start, llm_end,
                          int((llm_end - llm_start).total_seconds() * 1000), seq,
                          llm_in, llm_out, llm_cost, model))
                    seq += 1
                    total_spans += 1

                # Tool spans
                for ti in range(min(n_tool, 30)):
                    tool_name, category, vendor = random.choice(tool_picks)
                    parent_id = random.choice(agent_span_ids)[0] if agent_span_ids else root_span_id
                    tool_start = started_at + timedelta(seconds=random.uniform(0, duration_s * 0.9))
                    tool_end   = tool_start + timedelta(seconds=random.uniform(0.1, 3))
                    is_error   = random.random() < 0.05
                    file_path  = fake_path(project)
                    cur.execute("""
                        INSERT INTO cloud_spans
                          (id, trace_id, workspace_id, parent_id, kind, name, status,
                           started_at, ended_at, duration_ms, depth, sequence,
                           tool_name, tool_input, tool_output, tool_is_error, vendor, category)
                        VALUES (%s,%s,%s,%s,'tool',%s,%s,%s,%s,%s,2,%s,%s,%s,%s,%s,%s,%s)
                    """, (
                        f"span-tool-{session_id}-{ti}", trace_id, ws_id, parent_id,
                        tool_name, "error" if is_error else "ok",
                        tool_start, tool_end,
                        int((tool_end - tool_start).total_seconds() * 1000), seq,
                        tool_name,
                        psycopg2.extras.Json({"path": file_path}),
                        "Error: file not found" if is_error else f"OK ({random.randint(10, 500)} lines)",
                        is_error, vendor, category,
                    ))
                    seq += 1
                    total_spans += 1

        if day_offset % 10 == 0:
            conn.commit()
            print(f"  ...day -{day_offset}: {total_sessions} sessions so far")

    conn.commit()
    print(f"\n✓ Seeded demo workspace '{DEMO_WS_SLUG}':")
    print(f"  Sessions : {total_sessions}")
    print(f"  Messages : {total_messages}")
    print(f"  Traces   : {total_traces}")
    print(f"  Spans    : {total_spans}")
    print(f"\n  Email    : {DEMO_EMAIL}")
    print(f"  WS ID    : {ws_id}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Delete and re-seed demo data")
    args = parser.parse_args()

    conn = psycopg2.connect(DB_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        seed(conn, reset=args.reset)
    finally:
        conn.close()
