"""Cursor AI editor session parser - reads SQLite vscdb files."""

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from spooling.config import CHARS_PER_TOKEN, CURSOR_HOME
from spooling.parser import ParsedSession, ParsedMessage
from spooling.providers.base import Provider
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.tracing import build_flat_trace_from_messages

CURSOR_CLI_PROJECTS = CURSOR_HOME / "projects"


def _candidate_bases():
    from spooling.config import app_support_bases
    return app_support_bases("Cursor")


class CursorProvider(Provider):
    type_id = "cursor"
    name = "Cursor"

    def default_data_path(self) -> Path:
        for base in _candidate_bases():
            ws = base / "workspaceStorage"
            if ws.exists():
                return ws
        return _candidate_bases()[0] / "workspaceStorage"

    def is_available(self) -> bool:
        return (
            any((b / "workspaceStorage").exists() or (b / "globalStorage").exists() for b in _candidate_bases())
            or CURSOR_CLI_PROJECTS.exists()
        )

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        files = []
        if data_path is not None:
            bases = [data_path.parent if data_path.name == "workspaceStorage" else data_path]
        else:
            bases = _candidate_bases()
        seen = set()
        for base in bases:
            ws_dir = base / "workspaceStorage" if (base / "workspaceStorage").exists() else base
            if ws_dir.exists():
                for vscdb in ws_dir.rglob("state.vscdb"):
                    if vscdb not in seen and _has_cursor_data(vscdb):
                        seen.add(vscdb); files.append(vscdb)
            global_db = base / "globalStorage" / "state.vscdb"
            if global_db.exists() and global_db not in seen and _has_cursor_data(global_db):
                seen.add(global_db); files.append(global_db)
        # Cursor CLI agent transcripts: ~/.cursor/projects/<slug>/agent-transcripts/**/*.jsonl
        if CURSOR_CLI_PROJECTS.exists():
            for transcript in CURSOR_CLI_PROJECTS.glob("*/agent-transcripts/**/*.jsonl"):
                if transcript not in seen:
                    seen.add(transcript); files.append(transcript)
        return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
        if file_path.suffix == ".jsonl":
            sessions = _parse_cli_transcript(file_path)
        else:
            sessions = []
            # Try chat data from ItemTable
            sessions.extend(_parse_chat_data(file_path))
            # Try composer data from cursorDiskKV
            sessions.extend(_parse_composer_data(file_path))
        for s in sessions:
            s.trace = build_flat_trace_from_messages(
                provider_id="cursor",
                session_id=s.session_id,
                project=s.project,
                title=s.title,
                messages=s.messages,
                cwd=s.cwd,
                git_branch=s.git_branch,
                model=s.model,
            )
        return sessions


def _has_cursor_data(db_path: Path) -> bool:
    """Check if a vscdb file contains Cursor chat or composer data."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()
        # Check ItemTable for chat data
        cursor.execute(
            "SELECT 1 FROM ItemTable WHERE key LIKE '%aichat%' OR key LIKE '%aiService%' LIMIT 1"
        )
        if cursor.fetchone():
            conn.close()
            return True
        # Check for cursorDiskKV table (composer data)
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cursorDiskKV'"
        )
        if cursor.fetchone():
            cursor.execute("SELECT 1 FROM cursorDiskKV WHERE key LIKE 'composerData:%' LIMIT 1")
            if cursor.fetchone():
                conn.close()
                return True
        conn.close()
    except Exception:
        pass
    return False


def _get_workspace_project(db_path: Path) -> str:
    """Try to get the project name from workspace.json alongside the vscdb."""
    ws_json = db_path.parent / "workspace.json"
    if ws_json.exists():
        try:
            data = json.loads(ws_json.read_text())
            folder = data.get("folder", "")
            # folder is usually a file:// URI
            if folder.startswith("file://"):
                return Path(folder[7:]).name
            return Path(folder).name if folder else db_path.parent.name
        except Exception:
            pass
    return db_path.parent.name


def _parse_chat_data(db_path: Path) -> list[ParsedSession]:
    """Parse Cursor chat tabs from ItemTable."""
    sessions = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()

        # Try known keys for chat data
        chat_keys = [
            "workbench.panel.aichat.view.aichat.chatdata",
            "aiService.prompts",
        ]
        for key in chat_keys:
            cursor.execute("SELECT value FROM ItemTable WHERE key = ?", (key,))
            row = cursor.fetchone()
            if not row:
                continue

            try:
                data = json.loads(row[0])
            except (json.JSONDecodeError, TypeError):
                continue

            tabs = data.get("tabs", [])
            if not tabs and isinstance(data, list):
                tabs = data

            project = _get_workspace_project(db_path)

            for tab in tabs:
                session = _parse_chat_tab(tab, project)
                if session:
                    sessions.append(session)

        conn.close()
    except Exception:
        pass
    return sessions


def _parse_chat_tab(tab: dict, project: str) -> ParsedSession | None:
    """Parse a single chat tab into a ParsedSession."""
    tab_id = tab.get("tabId", str(uuid.uuid4()))
    title = tab.get("chatTitle", "")
    bubbles = tab.get("bubbles", [])
    if not bubbles:
        return None

    messages = []
    for i, bubble in enumerate(bubbles):
        # Role can be string or int (1=user, 2=assistant)
        role_raw = bubble.get("type", bubble.get("role", ""))
        if isinstance(role_raw, int):
            role = "user" if role_raw == 1 else "assistant"
        else:
            role = "user" if role_raw == "user" else "assistant"

        content = bubble.get("rawText", bubble.get("text", bubble.get("content", "")))
        if not content or not content.strip():
            continue

        model = bubble.get("modelId", bubble.get("model", ""))
        est_tokens = max(1, len(content) // CHARS_PER_TOKEN)

        messages.append(ParsedMessage(
            uuid=f"{tab_id}-{i}",
            session_id=tab_id,
            role=role,
            content=content,
            timestamp=None,
            estimated_tokens=est_tokens,
        ))

    if not messages:
        return None

    if not title:
        first_user = next((m for m in messages if m.role == "user"), None)
        if first_user:
            title = first_user.content[:80].replace("\n", " ").strip()
            if len(first_user.content) > 80:
                title += "..."

    return ParsedSession(
        session_id=f"cursor-chat-{tab_id}",
        project=project,
        messages=messages,
        title=title,
        model=messages[0].uuid if messages else None,  # Cursor doesn't always expose model
        provider_id="cursor",
    )


def _parse_composer_data(db_path: Path) -> list[ParsedSession]:
    """Parse Cursor composer/agent sessions from cursorDiskKV table."""
    sessions = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()

        # Check if table exists
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cursorDiskKV'"
        )
        if not cursor.fetchone():
            conn.close()
            return []

        cursor.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
        )
        rows = cursor.fetchall()
        conn.close()

        project = _get_workspace_project(db_path)

        for key, value in rows:
            try:
                data = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                continue
            session = _parse_composer_session(data, project)
            if session:
                sessions.append(session)

    except Exception:
        pass
    return sessions


def _parse_composer_session(data: dict, project: str) -> ParsedSession | None:
    """Parse a single composer session."""
    composer_id = data.get("composerId", str(uuid.uuid4()))
    name = data.get("name", "")
    conversation = data.get("conversation", [])
    if not conversation:
        return None

    model_config = data.get("modelConfig", {})
    model = model_config.get("modelName", "")
    created_at = _parse_cursor_ts(data.get("createdAt"))
    updated_at = _parse_cursor_ts(data.get("lastUpdatedAt"))

    messages = []
    for i, msg in enumerate(conversation):
        role_raw = msg.get("type", msg.get("role", 2))
        if isinstance(role_raw, int):
            role = "user" if role_raw == 1 else "assistant"
        else:
            role = "user" if role_raw == "user" else "assistant"

        content = msg.get("text", msg.get("content", ""))
        if not content or not content.strip():
            continue

        est_tokens = max(1, len(content) // CHARS_PER_TOKEN)
        messages.append(ParsedMessage(
            uuid=f"{composer_id}-{i}",
            session_id=composer_id,
            role=role,
            content=content,
            timestamp=created_at,
            estimated_tokens=est_tokens,
        ))

    if not messages:
        return None

    title = name
    if not title:
        first_user = next((m for m in messages if m.role == "user"), None)
        if first_user:
            title = first_user.content[:80].replace("\n", " ").strip()
            if len(first_user.content) > 80:
                title += "..."

    return ParsedSession(
        session_id=f"cursor-composer-{composer_id}",
        project=project,
        messages=messages,
        started_at=created_at,
        ended_at=updated_at,
        model=model,
        title=title,
        provider_id="cursor",
    )


def _parse_cursor_ts(raw) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        # Could be ms or seconds
        if raw > 1e12:
            return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _cli_blocks(content) -> tuple[str, list, list[str]]:
    """Flatten a CLI transcript message's content blocks."""
    if isinstance(content, str):
        return content, [], []
    if not isinstance(content, list):
        return "", [], []
    chunks: list[str] = []
    details = []
    labels = []
    for b in content:
        if isinstance(b, str):
            chunks.append(b)
            continue
        if not isinstance(b, dict):
            continue
        btype = str(b.get("type") or "").lower()
        if btype in ("text", "input_text", "output_text"):
            if b.get("text"):
                chunks.append(b["text"])
        elif btype in ("thinking", "reasoning"):
            txt = b.get("text") or b.get("thinking")
            if txt:
                chunks.append(f"[reasoning] {txt[:2000]}")
        elif btype == "tool_use" or "tool" in btype:
            name = b.get("name") or b.get("tool_name") or "tool"
            args = b.get("input") or b.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    args = {}
            detail = tool_detail(name, b.get("id"), args, b.get("output") or b.get("result"))
            details.append(detail)
            labels.append(detail.name)
            chunks.append(f"[tool: {detail.name}]")
    return "\n".join(c for c in chunks if c), details, labels


def _parse_cli_transcript(file_path: Path) -> list[ParsedSession]:
    """Parse a Cursor CLI ``agent-transcripts`` JSONL file.

    Records are either Claude-style ``{"type", "message": {"role", "content"}}``
    or a flat ``{"role"/"type", "content"/"text"}``; both are handled.
    """
    records = []
    try:
        with open(file_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError:
        return []
    if not records:
        return []

    session_id = f"cursor-cli-{file_path.stem}"
    messages: list[ParsedMessage] = []
    for idx, rec in enumerate(records):
        inner = rec.get("message") if isinstance(rec.get("message"), dict) else None
        if inner is not None:
            role = inner.get("role")
            content = inner.get("content")
        else:
            role = rec.get("role") or rec.get("type")
            content = rec.get("content") or rec.get("text")
        if role not in ("user", "assistant", "system", "tool"):
            continue
        body, details, labels = _cli_blocks(content)
        if not body.strip() and not details:
            continue
        messages.append(ParsedMessage(
            uuid=f"{session_id}-{idx}",
            session_id=session_id,
            role=role,
            content=body,
            timestamp=to_dt(rec.get("timestamp") or rec.get("ts") or rec.get("created_at")),
            tools_used=labels,
            tool_details=details,
            estimated_tokens=max(1, len(body) // CHARS_PER_TOKEN),
        ))

    if not messages:
        return []
    return [ParsedSession(
        session_id=session_id,
        project=file_path.parent.parent.parent.name if file_path.parent.parent.parent else "cursor-cli",
        messages=messages,
        started_at=messages[0].timestamp,
        ended_at=messages[-1].timestamp,
        title=derive_title(messages, None),
        provider_id="cursor",
    )]
