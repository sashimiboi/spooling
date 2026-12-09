"""GitHub Copilot CLI sessions.

The Copilot CLI writes an append-only event log per session at
``~/.copilot/session-state/<session-id>/events.jsonl`` (``COPILOT_HOME``
overrides the base). The event schema is not formally documented and has
changed between releases, so this parser is deliberately defensive: it looks
for the role and text on the common shapes and ignores events it can't read.
"""

from __future__ import annotations

import json
from pathlib import Path

from spooling.config import COPILOT_CLI_DIR
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages

_EVENT_FILES = ("events.jsonl",)


def _first(d: dict, *keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        out = []
        for part in value:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                out.append(part.get("text") or part.get("content") or "")
        return "\n".join(p for p in out if isinstance(p, str) and p)
    return ""


def _role_content(ev: dict) -> tuple[str | None, str, dict | None]:
    """Return (role, text, tool_detail_kwargs) for a single event."""
    etype = str(ev.get("type") or ev.get("event") or "").lower()
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

    message = ev.get("message") if isinstance(ev.get("message"), dict) else data.get("message")
    if isinstance(message, dict):
        role = message.get("role")
        return role, _text(message.get("content")), None

    for key in ("user_message", "assistant_message", "userMessage", "assistantMessage"):
        if key in ev:
            role = "user" if key.lower().startswith("user") else "assistant"
            return role, _text(ev[key]), None

    if "tool" in etype:
        name = ev.get("tool_name") or ev.get("toolName") or data.get("tool_name") or data.get("toolName") or "tool"
        args = ev.get("arguments") or ev.get("input") or data.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                args = {}
        return "assistant", "", {"name": name, "raw_input": args, "call_id": ev.get("id")}

    if etype in ("user", "assistant"):
        return etype, _text(_first(ev, "content", "text", "prompt", "response") or ""), None
    if etype.endswith("_message") or etype.endswith("message"):
        role = "user" if "user" in etype else "assistant" if "assistant" in etype else None
        return role, _text(_first(data, "content", "text", "message") or _first(ev, "content", "text") or ""), None

    return None, "", None


class CopilotCliProvider(Provider):
    type_id = "copilot-cli"
    name = "GitHub Copilot CLI"

    def default_data_path(self) -> Path:
        return COPILOT_CLI_DIR / "session-state"

    def is_available(self) -> bool:
        return self.resolved_data_path().exists()

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        base = data_path or self.resolved_data_path()
        if not base.exists():
            return []
        found = []
        for name in _EVENT_FILES:
            found.extend(base.glob(f"*/{name}"))
        return sorted(found, key=lambda f: f.stat().st_mtime, reverse=True)

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
        events = []
        try:
            with open(file_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(ev, dict):
                        events.append(ev)
        except OSError:
            return []
        if not events:
            return []

        session_id = f"copilot-cli-{file_path.parent.name}"
        stamps = []
        messages: list[ParsedMessage] = []
        for idx, ev in enumerate(events):
            role, text, tool = _role_content(ev)
            ts = _first(ev, "timestamp", "ts", "time", "created_at")
            if isinstance(ts, (int, float)):
                stamps.append(ts)
            details = []
            chunks = []
            if text.strip():
                chunks.append(text)
            if tool:
                detail = tool_detail(tool["name"], tool.get("call_id"), tool.get("raw_input"))
                details.append(detail)
                chunks.append(f"[tool: {detail.name}]")
            if role not in ("user", "assistant", "system", "tool"):
                if not details:
                    continue
                role = "assistant"
            body = "\n".join(chunks)
            if not body.strip():
                continue
            messages.append(
                ParsedMessage(
                    uuid=f"{session_id}-{idx}",
                    session_id=session_id,
                    role=role,
                    content=body,
                    timestamp=to_dt(ts),
                    tools_used=[d.name for d in details],
                    tool_details=details,
                    estimated_tokens=max(1, len(body) // 4),
                )
            )

        if not messages:
            return []

        project = file_path.parent.name
        started = to_dt(min(stamps)) if stamps else None
        ended = to_dt(max(stamps)) if stamps else None
        session = ParsedSession(
            session_id=session_id,
            project=project,
            messages=messages,
            started_at=started,
            ended_at=ended,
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
