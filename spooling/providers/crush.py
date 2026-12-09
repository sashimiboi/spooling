"""Crush (charmbracelet/crush) session parser.

Crush keeps one SQLite database per project (``crush.db``) and registers the
projects in ``~/.local/share/crush/projects.json`` (``CRUSH_HOME`` overrides the
base). Each database has a ``sessions`` table and a ``messages`` table whose
content is stored as a JSON ``parts`` array.

Because the schema is still evolving, table and column names are discovered at
runtime and unknown shapes are skipped rather than raising.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from spooling.config import CRUSH_DIR
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    except sqlite3.Error:
        return []


def _pick(cols: list[str], *names: str) -> str | None:
    for n in names:
        if n in cols:
            return n
    return None


def _parts_to_message(parts, session_id: str, uuid, role: str, ts, cwd: str | None):
    if isinstance(parts, str):
        try:
            parts = json.loads(parts)
        except (json.JSONDecodeError, TypeError):
            parts = [{"type": "text", "text": parts}]
    if not isinstance(parts, list):
        parts = []

    chunks: list[str] = []
    details = []
    for p in parts:
        if isinstance(p, str):
            chunks.append(p)
            continue
        if not isinstance(p, dict):
            continue
        ptype = str(p.get("type") or "").lower()
        if ptype in ("text", "input_text", "output_text"):
            if p.get("text"):
                chunks.append(p["text"])
        elif ptype in ("reasoning", "thinking"):
            txt = p.get("text") or p.get("thinking")
            if txt:
                chunks.append(f"[reasoning] {txt[:2000]}")
        elif "tool" in ptype:
            name = p.get("name") or p.get("tool_name") or p.get("toolName") or "tool"
            args = p.get("input") or p.get("args") or p.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    args = {}
            detail = tool_detail(name, p.get("id") or p.get("tool_call_id"), args, p.get("output") or p.get("result"))
            details.append(detail)
            chunks.append(f"[tool: {detail.name}]")

    body = "\n".join(c for c in chunks if c)
    if not body.strip() and not details:
        return None
    return ParsedMessage(
        uuid=str(uuid),
        session_id=session_id,
        role=role,
        content=body,
        timestamp=to_dt(ts),
        cwd=cwd,
        tools_used=[d.name for d in details],
        tool_details=details,
        estimated_tokens=max(1, len(body) // 4),
    )


class CrushProvider(Provider):
    type_id = "crush"
    name = "Crush"

    def default_data_path(self) -> Path:
        return CRUSH_DIR

    def is_available(self) -> bool:
        return bool(self.discover_session_files())

    def _project_dbs(self) -> list[Path]:
        dbs: list[Path] = []
        projects = CRUSH_DIR / "projects.json"
        data = None
        try:
            data = json.loads(projects.read_text())
        except (OSError, json.JSONDecodeError, TypeError):
            data = None
        candidates = []
        if isinstance(data, dict):
            candidates = list(data.values())
        elif isinstance(data, list):
            candidates = data
        for entry in candidates:
            if isinstance(entry, str):
                candidates_path = entry
            elif isinstance(entry, dict):
                candidates_path = (
                    entry.get("db") or entry.get("database") or entry.get("data_dir")
                    or entry.get("dir") or entry.get("path")
                )
            else:
                continue
            if not candidates_path:
                continue
            p = Path(candidates_path).expanduser()
            if p.is_file():
                dbs.append(p)
            elif p.is_dir() and (p / "crush.db").exists():
                dbs.append(p / "crush.db")
        for pattern in ("**/crush.db", "**/*.db"):
            if CRUSH_DIR.exists():
                dbs.extend(CRUSH_DIR.glob(pattern))
        for root in (Path.home() / ".crush",):
            if root.exists():
                dbs.extend(root.glob("**/crush.db"))
        seen = {}
        for db in dbs:
            if db.is_file():
                seen[str(db)] = db
        return sorted(seen.values(), key=lambda f: f.stat().st_mtime, reverse=True)

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        if data_path:
            if data_path.is_file():
                return [data_path]
            return sorted(data_path.glob("**/crush.db"))
        return self._project_dbs()

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
        try:
            conn = sqlite3.connect(f"file:{file_path}?mode=ro", uri=True)
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        sessions: list[ParsedSession] = []
        try:
            s_table = "sessions" if _columns(conn, "sessions") else "session" if _columns(conn, "session") else None
            m_table = "messages" if _columns(conn, "messages") else "message" if _columns(conn, "message") else None
            if not s_table or not m_table:
                return []
            s_cols = _columns(conn, s_table)
            m_cols = _columns(conn, m_table)
            sid_c = _pick(s_cols, "id", "session_id")
            title_c = _pick(s_cols, "title", "name", "summary")
            cwd_c = _pick(s_cols, "cwd", "working_dir", "directory", "root")
            start_c = _pick(s_cols, "created_at", "started_at", "created", "time_created")
            end_c = _pick(s_cols, "updated_at", "ended_at", "updated", "time_updated")
            model_c = _pick(s_cols, "model", "model_id", "modelID")

            m_sid_c = _pick(m_cols, "session_id", "sessionId", "session")
            m_role_c = _pick(m_cols, "role")
            m_parts_c = _pick(m_cols, "parts", "content", "data", "message")
            m_id_c = _pick(m_cols, "id", "uuid", "message_id")
            m_ts_c = _pick(m_cols, "created_at", "timestamp", "time", "ts", "created")

            if not sid_c or not m_sid_c or not m_role_c or not m_parts_c:
                return []

            for s in conn.execute(f"SELECT * FROM {s_table}").fetchall():
                sid = s[sid_c]
                if sid is None:
                    continue
                cwd = s[cwd_c] if cwd_c else None
                rows = conn.execute(
                    f"SELECT * FROM {m_table} WHERE {m_sid_c} = ?"
                    + (f" ORDER BY {m_ts_c}" if m_ts_c else ""),
                    (sid,),
                ).fetchall()
                messages = []
                for m in rows:
                    msg = _parts_to_message(
                        m[m_parts_c], str(sid), m[m_id_c] if m_id_c else len(messages),
                        m[m_role_c] or "assistant", m[m_ts_c] if m_ts_c else None, cwd,
                    )
                    if msg:
                        messages.append(msg)
                if not messages:
                    continue
                project = Path(cwd).name if cwd else file_path.stem
                session = ParsedSession(
                    session_id=str(sid),
                    project=project,
                    messages=messages,
                    started_at=to_dt(s[start_c]) if start_c else None,
                    ended_at=to_dt(s[end_c]) if end_c else None,
                    cwd=cwd,
                    model=s[model_c] if model_c else None,
                    title=derive_title(messages, s[title_c] if title_c else None),
                    provider_id=self.type_id,
                )
                session.trace = build_flat_trace_from_messages(
                    provider_id=self.type_id,
                    session_id=str(sid),
                    project=project,
                    title=session.title,
                    messages=messages,
                    cwd=cwd,
                    model=session.model,
                )
                sessions.append(session)
        except sqlite3.Error:
            return sessions
        finally:
            conn.close()
        return sessions
