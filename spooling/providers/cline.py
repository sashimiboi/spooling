"""Cline and Roo Code session parsers.

Both VS Code extensions keep a directory per task under
``<globalStorage>/<extension-id>/tasks/<taskId>/`` containing:

* ``api_conversation_history.json`` — the Anthropic-style conversation: a list
  of ``{"role", "content"}`` records where ``content`` is a string or a list of
  ``text`` / ``tool_use`` / ``tool_result`` blocks. This is the clean source of
  messages and tool calls.
* ``ui_messages.json`` — the rendered chat (``{"ts", "type", "say"/"ask",
  "text"}``); used only for the task title and start/end timestamps.

Newer Cline builds moved the per-task directory to ``~/.cline/data/tasks``; we
scan that too. Roo shares the layout under ``rooveterinaryinc.roo-cline``.
"""

from __future__ import annotations

import json
from pathlib import Path

from spooling.config import VSCODE_GLOBAL_STORAGE
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt, tool_detail
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages

_EXTENSION_ID = "saoudrizwan.claude-dev"
_TASK_FILE = "api_conversation_history.json"


def _blocks_text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(p for p in parts if p)


def _parse_history(history: list, session_id: str, cwd: str | None) -> list[ParsedMessage]:
    messages: list[ParsedMessage] = []
    details_by_id: dict[str, object] = {}
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item.get("content")
        chunks: list[str] = []
        details: list = []

        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    if block.get("text"):
                        chunks.append(block["text"])
                elif btype == "tool_use":
                    detail = tool_detail(
                        block.get("name"), block.get("id"), block.get("input")
                    )
                    details.append(detail)
                    details_by_id[detail.tool_use_id] = detail
                    chunks.append(f"[tool: {detail.name}]")
                elif btype == "tool_result":
                    tid = str(block.get("tool_use_id") or "")
                    preview = _blocks_text(block.get("content"))
                    if tid and tid in details_by_id and preview:
                        details_by_id[tid].result_preview = preview[:1000]
                elif btype == "thinking" and block.get("thinking"):
                    chunks.append(f"[reasoning] {block['thinking'][:2000]}")
        else:
            text = _blocks_text(content)
            if text:
                chunks.append(text)

        body = "\n".join(c for c in chunks if c)
        if not body:
            continue
        messages.append(
            ParsedMessage(
                uuid=f"{session_id}-{idx}",
                session_id=session_id,
                role=role,
                content=body,
                timestamp=None,
                cwd=cwd,
                tools_used=[d.name for d in details],
                tool_details=details,
                estimated_tokens=max(1, len(body) // 4),
            )
        )
    return messages


def _load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _ui_meta(task_dir: Path) -> tuple[str | None, object, object]:
    """Return (title, started_at, ended_at) from ui_messages.json if present."""
    data = _load_json(task_dir / "ui_messages.json")
    if not isinstance(data, list):
        return None, None, None
    title = None
    stamps = []
    for m in data:
        if not isinstance(m, dict):
            continue
        ts = m.get("ts")
        if isinstance(ts, (int, float)):
            stamps.append(ts)
        if title is None and m.get("say") == "task" and isinstance(m.get("text"), str):
            title = m["text"].strip()[:80]
    if not stamps:
        return title, None, None
    return title, to_dt(min(stamps)), to_dt(max(stamps))


class _ClineLikeProvider(Provider):
    extension_id = _EXTENSION_ID
    extra_roots: list[Path] = []

    def _task_roots(self) -> list[Path]:
        return [VSCODE_GLOBAL_STORAGE / self.extension_id / "tasks", *self.extra_roots]

    def default_data_path(self) -> Path:
        return self._task_roots()[0]

    def is_available(self) -> bool:
        return any(root.exists() for root in self._task_roots())

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        roots = [data_path] if data_path else self._task_roots()
        found: list[Path] = []
        for root in roots:
            if root and root.exists():
                found.extend(root.glob(f"*/{_TASK_FILE}"))
        return sorted(found, key=lambda f: f.stat().st_mtime, reverse=True)

    def parse_session_file(self, file_path: Path) -> list[ParsedSession]:
        history = _load_json(file_path)
        if not isinstance(history, list) or not history:
            return []
        task_dir = file_path.parent
        session_id = f"{self.type_id}-{task_dir.name}"
        title, started_at, ended_at = _ui_meta(task_dir)
        messages = _parse_history(history, session_id, cwd=None)
        if not messages:
            return []
        session = ParsedSession(
            session_id=session_id,
            project=task_dir.name,
            messages=messages,
            started_at=started_at,
            ended_at=ended_at,
            title=derive_title(messages, title),
            provider_id=self.type_id,
        )
        session.trace = build_flat_trace_from_messages(
            provider_id=self.type_id,
            session_id=session_id,
            project=session.project,
            title=session.title,
            messages=messages,
            model=None,
        )
        return [session]


class ClineProvider(_ClineLikeProvider):
    type_id = "cline"
    name = "Cline"
    extra_roots = [Path.home() / ".cline" / "data" / "tasks"]


class RooProvider(_ClineLikeProvider):
    type_id = "roo"
    name = "Roo Code"
    extension_id = "rooveterinaryinc.roo-cline"
    extra_roots = [Path.home() / ".roo" / "data" / "tasks"]
