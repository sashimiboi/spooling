"""Goose (block/goose) session parser.

Goose writes one JSONL transcript per conversation under
``~/.local/share/goose/sessions/<id>.jsonl`` (``GOOSE_HOME`` overrides the base).
Each line is a message: ``{"role", "created", "content": [...]}`` where content
blocks are ``text``, ``thinking``, ``toolRequest`` (``toolCall.value.name`` +
``arguments``) and ``toolResponse``. Newer builds also ship a ``sessions.db``;
we read the JSONL transcripts, which carry the full conversation.
"""

from __future__ import annotations

import json
from pathlib import Path

from spooling.config import GOOSE_DIR
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages


def _content(blocks) -> tuple[str, list, list[str]]:
    if isinstance(blocks, str):
        return blocks, [], []
    if not isinstance(blocks, list):
        return "", [], []
    chunks: list[str] = []
    details = []
    labels: list[str] = []
    for b in blocks:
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
            txt = b.get("thinking") or b.get("text")
            if txt:
                chunks.append(f"[reasoning] {txt[:2000]}")
        elif btype == "toolrequest":
            call = (b.get("toolCall") or {}).get("value") or {}
            name = call.get("name") or "tool"
            args = call.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    args = {}
            detail = tool_detail(name, b.get("id") or call.get("id"), args)
            details.append(detail)
            labels.append(detail.name)
            chunks.append(f"[tool: {detail.name}]")
        elif btype == "toolresponse":
            result = (b.get("toolResult") or {}).get("value") or {}
            content = result.get("content")
            text = ""
            if isinstance(content, list):
                text = "\n".join(
                    c.get("text", "") for c in content if isinstance(c, dict) and c.get("text")
                )
            elif isinstance(content, str):
                text = content
            if text and details:
                details[-1].result_preview = text[:1000]
    return "\n".join(c for c in chunks if c), details, labels


class GooseProvider(Provider):
    type_id = "goose"
    name = "Goose"

    def default_data_path(self) -> Path:
        return GOOSE_DIR / "sessions"

    def is_available(self) -> bool:
        return self.resolved_data_path().exists()

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        base = data_path or self.resolved_data_path()
        if not base.exists():
            return []
        files = list(base.glob("*.jsonl")) + list(base.glob("*.json"))
        return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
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

        session_id = f"goose-{file_path.stem}"
        messages: list[ParsedMessage] = []
        for idx, rec in enumerate(records):
            role = rec.get("role")
            if role not in ("user", "assistant", "system", "tool"):
                continue
            body, details, labels = _content(rec.get("content"))
            if not body.strip() and not details:
                continue
            messages.append(
                ParsedMessage(
                    uuid=str(rec.get("id") or f"{session_id}-{idx}"),
                    session_id=session_id,
                    role=role,
                    content=body,
                    timestamp=to_dt(rec.get("created") or rec.get("timestamp")),
                    tools_used=labels,
                    tool_details=details,
                    estimated_tokens=max(1, len(body) // 4),
                )
            )

        if not messages:
            return []

        project = file_path.stem
        session = ParsedSession(
            session_id=session_id,
            project=project,
            messages=messages,
            started_at=messages[0].timestamp,
            ended_at=messages[-1].timestamp,
            title=derive_title(messages, None),
            provider_id=self.type_id,
        )
        session.trace = build_flat_trace_from_messages(
            provider_id=self.type_id,
            session_id=session_id,
            project=project,
            title=session.title,
            messages=messages,
        )
        return [session]
