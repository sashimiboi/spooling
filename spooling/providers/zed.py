"""Zed editor chat threads.

Zed stores all agent threads in ``<Zed>/threads/threads.db`` (SQLite). On macOS
``<Zed>`` is ``~/Library/Application Support/Zed``; on Linux it's
``~/.local/share/zed``. The ``threads`` table keeps the serialized thread in a
``data`` column that newer builds compress with zstd and older builds store as
plain JSON.

The internal thread schema is not stable and is only partially documented, so
this parser is best-effort: it decompresses/decodes what it can and yields
nothing for rows it cannot understand. Requires the optional ``zstandard``
package for compressed rows; without it those rows are skipped.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from spooling.config import ZED_DIR
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages


def _decompress(raw: bytes) -> bytes:
    try:
        import zstandard  # type: ignore

        return zstandard.ZstdDecompressor().decompress(raw, max_output_size=64 * 1024 * 1024)
    except Exception:
        return raw


def _decode(data):
    if isinstance(data, memoryview):
        data = bytes(data)
    if isinstance(data, bytes):
        data = _decompress(data)
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(data, str):
        try:
            return json.loads(data)
        except json.JSONDecodeError:
            return None
    if isinstance(data, dict):
        return data
    return None


def _blocks(content) -> tuple[str, list, list[str]]:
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
        if btype in ("text", "message"):
            if b.get("text") or b.get("content"):
                chunks.append(b.get("text") or b.get("content"))
        elif btype in ("thinking", "reasoning"):
            txt = b.get("text") or b.get("thinking")
            if txt:
                chunks.append(f"[reasoning] {txt[:2000]}")
        elif "tool" in btype:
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


class ZedProvider(Provider):
    type_id = "zed"
    name = "Zed"

    def default_data_path(self) -> Path:
        return ZED_DIR / "threads" / "threads.db"

    def is_available(self) -> bool:
        return self.resolved_data_path().exists()

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        db = data_path or self.resolved_data_path()
        return [db] if db.exists() else []

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
        try:
            conn = sqlite3.connect(f"file:{file_path}?mode=ro", uri=True)
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        sessions: list[ParsedSession] = []
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(threads)")]
            if not cols:
                return []
            id_c = next((c for c in ("id", "thread_id") if c in cols), None)
            data_c = next((c for c in ("data", "thread", "json") if c in cols), None)
            title_c = next((c for c in ("summary", "title", "name") if c in cols), None)
            updated_c = next((c for c in ("updated_at", "updated", "created_at") if c in cols), None)
            if not id_c or not data_c:
                return []

            for row in conn.execute("SELECT * FROM threads").fetchall():
                thread = _decode(row[data_c])
                if not isinstance(thread, dict):
                    continue
                raw_messages = (
                    thread.get("messages") or thread.get("turns")
                    or thread.get("conversation") or []
                )
                if not isinstance(raw_messages, list):
                    continue
                sid = str(row[id_c])
                messages: list[ParsedMessage] = []
                for i, m in enumerate(raw_messages):
                    if not isinstance(m, dict):
                        continue
                    role = m.get("role") or m.get("author") or "assistant"
                    if isinstance(role, dict):
                        role = role.get("role") or role.get("type") or "assistant"
                    content = m.get("content") or m.get("text") or m.get("message")
                    body, details, labels = _blocks(content)
                    if not body.strip() and not details:
                        continue
                    messages.append(
                        ParsedMessage(
                            uuid=f"{sid}-{i}",
                            session_id=sid,
                            role=role,
                            content=body,
                            timestamp=to_dt(m.get("timestamp") or m.get("created_at")),
                            tools_used=labels,
                            tool_details=details,
                            estimated_tokens=max(1, len(body) // 4),
                        )
                    )
                if not messages:
                    continue
                title = None
                if title_c:
                    summary = row[title_c]
                    if isinstance(summary, str):
                        try:
                            summary_obj = json.loads(summary)
                            title = summary_obj.get("title") if isinstance(summary_obj, dict) else summary
                        except json.JSONDecodeError:
                            title = summary
                session = ParsedSession(
                    session_id=f"zed-{sid}",
                    project="zed",
                    messages=messages,
                    ended_at=to_dt(row[updated_c]) if updated_c else None,
                    title=derive_title(messages, thread.get("title") or title),
                    provider_id=self.type_id,
                )
                session.trace = build_flat_trace_from_messages(
                    provider_id=self.type_id,
                    session_id=session.session_id,
                    project="zed",
                    title=session.title,
                    messages=messages,
                )
                sessions.append(session)
        except sqlite3.Error:
            return sessions
        finally:
            conn.close()
        return sessions
