"""Hermes agent sessions.

Hermes keeps a single SQLite database at ``~/.hermes/state.db`` (override with
``HERMES_HOME`` or a ``paths.json`` entry). Two tables matter:

* ``sessions`` — one row per conversation: ``id``, ``source``, ``model``,
  ``started_at`` / ``ended_at`` (unix seconds as REAL), ``cwd``, ``title``,
  token/cost roll-ups and an optional ``parent_session_id`` for hand-offs.
* ``messages`` — ordered by ``timestamp`` (unix seconds): ``role``,
  ``content`` (plain text), ``tool_calls`` (JSON, OpenAI shape), ``tool_name``
  and free-text ``reasoning``.

Sessions are versioned by their latest message timestamp so unchanged
conversations are skipped after the first sync.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from spooling.config import HERMES_DB
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, message, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages


def _tool_details(raw_calls, tool_name: str | None, tool_call_id: str | None):
    """Turn a messages row's tool payload into ToolCallDetail list + labels."""
    details = []
    labels = []
    parsed = raw_calls
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (json.JSONDecodeError, TypeError):
            parsed = None
    if isinstance(parsed, list):
        for tc in parsed:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = fn.get("name") or tc.get("name") or tc.get("tool_name") or "tool"
            args = fn.get("arguments", tc.get("arguments"))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    args = {}
            details.append(tool_detail(name, tc.get("id") or tc.get("tool_call_id"), args))
            labels.append(details[-1].name)
    elif tool_name:
        details.append(tool_detail(tool_name, tool_call_id, {}))
        labels.append(details[-1].name)
    return details, labels


def _build_message(row: sqlite3.Row, session_id: str, cwd: str | None) -> ParsedMessage:
    content = row["content"] or ""
    if not isinstance(content, str):
        content = json.dumps(content)
    details, labels = _tool_details(row["tool_calls"], row["tool_name"], row["tool_call_id"])

    chunks: list[str] = []
    reasoning = row["reasoning"] or row["reasoning_content"] or ""
    if isinstance(reasoning, str) and reasoning.strip():
        chunks.append(f"[reasoning] {reasoning.strip()}")
    if content.strip():
        chunks.append(content)
    for label in labels:
        chunks.append(f"[tool: {label}]")

    role = row["role"] or "unknown"
    return message(
        uuid=row["id"],
        session_id=session_id,
        role=role,
        content="\n".join(chunks),
        timestamp=row["timestamp"],
        cwd=cwd,
        tool_details=details,
    )


class HermesProvider(Provider):
    type_id = "hermes"
    name = "Hermes"
    incremental = True

    def default_data_path(self) -> Path:
        return HERMES_DB

    def is_available(self) -> bool:
        return self.resolved_data_path().exists()

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        db = data_path or self.resolved_data_path()
        return [db] if db.exists() else []

    @staticmethod
    def source_key_for(file_path: Path, session_id: str) -> str:
        return f"{file_path}#{session_id}"

    def parse_session_file(
        self, file_path: Path, synced: dict[str, int] | None = None
    ) -> list[ParsedSession]:
        try:
            conn = sqlite3.connect(f"file:{file_path}?mode=ro", uri=True)
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        sessions: list[ParsedSession] = []
        try:
            versions: dict[str, float] = {}
            for sid, ts in conn.execute(
                "SELECT session_id, MAX(timestamp) FROM messages GROUP BY session_id"
            ):
                if ts is not None:
                    versions[sid] = float(ts)

            rows = conn.execute(
                "SELECT id, source, model, started_at, ended_at, cwd, title, "
                "parent_session_id, input_tokens, output_tokens FROM sessions "
                "ORDER BY started_at"
            ).fetchall()

            for s in rows:
                sid = s["id"]
                key = self.source_key_for(file_path, sid)
                version_raw = max(
                    versions.get(sid, 0.0),
                    float(s["ended_at"] or 0.0),
                    float(s["started_at"] or 0.0),
                )
                version = int(version_raw * 1_000_000)
                if synced is not None and synced.get(key) == version:
                    continue

                msg_rows = conn.execute(
                    "SELECT id, role, content, tool_call_id, tool_calls, tool_name, "
                    "timestamp, reasoning, reasoning_content FROM messages "
                    "WHERE session_id = ? ORDER BY timestamp, id",
                    (sid,),
                ).fetchall()
                cwd = s["cwd"] or None
                messages = [
                    _build_message(m, sid, cwd)
                    for m in msg_rows
                    if m["role"] in ("user", "assistant", "tool", "system")
                ]
                if not messages:
                    continue

                project = Path(cwd).name if cwd else "(unknown)"
                session = ParsedSession(
                    session_id=sid,
                    project=project,
                    messages=messages,
                    started_at=to_dt(s["started_at"]),
                    ended_at=to_dt(s["ended_at"]),
                    cwd=cwd,
                    title=derive_title(messages, s["title"]),
                    model=s["model"],
                    provider_id=self.type_id,
                    source_key=key,
                    source_version=version,
                )
                session.trace = build_flat_trace_from_messages(
                    provider_id=self.type_id,
                    session_id=sid,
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
