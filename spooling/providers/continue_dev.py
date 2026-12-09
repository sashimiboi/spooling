"""Continue (continuedev) session parser.

Continue stores one JSON file per chat under ``<global>/sessions/<uuid>.json``
(``<global>`` defaults to ``~/.continue``, override with ``CONTINUE_GLOBAL_DIR``).
Each file has a ``history`` array of ``{"message": {"role", "content"}}`` turns
plus ``title`` and ``workspaceDirectory``. ``<global>/sessions.json`` holds an
index with titles and ``dateCreated`` timestamps.

Module is named ``continue_dev`` because ``continue`` is a Python keyword.
"""

from __future__ import annotations

import json
from pathlib import Path

from spooling.config import CONTINUE_DIR
from spooling.parser import ParsedMessage, ParsedSession
from spooling.providers._shared import derive_title, to_dt
from spooling.providers.base import Provider
from spooling.tracing import build_flat_trace_from_messages


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    out.append(part.get("text", ""))
            elif isinstance(part, str):
                out.append(part)
        return "\n".join(p for p in out if p)
    if isinstance(content, dict) and content.get("type") == "text":
        return content.get("text", "")
    return ""


class ContinueProvider(Provider):
    type_id = "continue"
    name = "Continue"
    incremental = True

    def default_data_path(self) -> Path:
        return CONTINUE_DIR / "sessions"

    def is_available(self) -> bool:
        return self.default_data_path().exists()

    def discover_session_files(self, data_path: Path | None = None) -> list[Path]:
        base = data_path or self.resolved_data_path()
        if not base.exists():
            return []
        return sorted(base.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)

    def _index(self) -> dict[str, dict]:
        data = None
        try:
            data = json.loads((CONTINUE_DIR / "sessions.json").read_text())
        except (OSError, json.JSONDecodeError, TypeError):
            return {}
        index: dict[str, dict] = {}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("sessionId"):
                    index[item["sessionId"]] = item
        return index

    @staticmethod
    def source_key_for(file_path: Path, session_id: str) -> str:
        return f"{file_path}#{session_id}"

    def parse_session_file(
        self, file_path: Path, synced: dict[str, int] | None = None
    ) -> list[ParsedSession]:
        try:
            raw = json.loads(file_path.read_text())
        except (OSError, json.JSONDecodeError, TypeError):
            return []
        if not isinstance(raw, dict):
            return []

        history = raw.get("history")
        if not isinstance(history, list) or not history:
            return []

        session_id = raw.get("sessionId") or file_path.stem
        key = self.source_key_for(file_path, session_id)
        version = int(file_path.stat().st_mtime_ns)
        if synced is not None and synced.get(key) == version:
            return []

        meta = self._index().get(session_id, {})
        cwd = raw.get("workspaceDirectory") or meta.get("workspaceDirectory")
        model = raw.get("modelTitle") or raw.get("model")
        created = raw.get("dateCreated") or meta.get("dateCreated")

        cwd = cwd or None
        messages: list[ParsedMessage] = []
        for idx, item in enumerate(history):
            msg = item.get("message") if isinstance(item, dict) else None
            if not isinstance(msg, dict):
                msg = item if isinstance(item, dict) else {}
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            text = _content_text(msg.get("content"))
            if not text.strip():
                continue
            messages.append(
                ParsedMessage(
                    uuid=f"{session_id}-{idx}",
                    session_id=session_id,
                    role=role,
                    content=text,
                    timestamp=to_dt(created),
                    cwd=cwd,
                    estimated_tokens=max(1, len(text) // 4),
                )
            )

        if not messages:
            return []

        project = Path(cwd).name if cwd else file_path.stem
        session = ParsedSession(
            session_id=session_id,
            project=project,
            messages=messages,
            started_at=to_dt(created),
            cwd=cwd,
            model=model,
            title=derive_title(messages, raw.get("title") or meta.get("title")),
            provider_id=self.type_id,
            source_key=key,
            source_version=version,
        )
        session.trace = build_flat_trace_from_messages(
            provider_id=self.type_id,
            session_id=session_id,
            project=project,
            title=session.title,
            messages=messages,
            cwd=cwd,
            model=model,
        )
        return [session]
