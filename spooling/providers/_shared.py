"""Small helpers shared by the session parsers.

Kept intentionally tiny and dependency-free so every provider can import it
without pulling in optional libraries.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from spooling.parser import (
    ParsedMessage,
    ToolCallDetail,
    _format_edit_diff,
    _summarize_tool_input,
)


def to_dt(value: Any) -> datetime | None:
    """Coerce a timestamp to an aware datetime.

    Accepts ISO-8601 strings and unix epochs in seconds, milliseconds,
    microseconds or nanoseconds (guessed from magnitude).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            v = float(value)
            if v <= 0:
                return None
            if v > 1e15:      # nanoseconds
                v /= 1e9
            elif v > 1e12:    # milliseconds
                v /= 1e3
            elif v > 1e10:    # microseconds
                v /= 1e6
            return datetime.fromtimestamp(v, tz=timezone.utc)
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None
            try:
                return datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                return to_dt(float(s))
    except (ValueError, OSError, OverflowError, TypeError):
        return None
    return None


def clip(text: Any, n: int) -> str:
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    return s if len(s) <= n else s[:n]


def derive_title(messages: list, explicit: Any = None, limit: int = 80) -> str:
    """Use the provider's own title if present, else the first user line."""
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    for m in messages:
        if getattr(m, "role", "") == "user" and m.content.strip():
            t = " ".join(m.content.split())
            return t[:limit] + ("..." if len(t) > limit else "")
    return ""


def tool_detail(
    name: Any,
    call_id: Any = None,
    raw_input: Any = None,
    output: Any = None,
    result_preview: str | None = None,
) -> ToolCallDetail:
    """Build a ToolCallDetail from loose provider data."""
    pretty = str(name or "tool")
    pretty = pretty[0].upper() + pretty[1:] if pretty else pretty
    inp = raw_input if isinstance(raw_input, dict) else {}
    input_summary = _summarize_tool_input(pretty, inp) if inp else ""
    if result_preview is None:
        if isinstance(output, (dict, list)):
            try:
                result_preview = clip(json.dumps(output), 500)
            except (TypeError, ValueError):
                result_preview = clip(output, 500)
        elif output is not None:
            result_preview = clip(output, 500)
        elif pretty == "Edit" and inp:
            result_preview = _format_edit_diff(inp)
    return ToolCallDetail(
        tool_use_id=str(call_id or ""),
        name=pretty,
        input_summary=input_summary,
        result_preview=result_preview or "",
        tool_input_raw=inp or None,
    )


def message(
    uuid: Any,
    session_id: str,
    role: str,
    content: str,
    timestamp: Any = None,
    cwd: str | None = None,
    tool_details: list[ToolCallDetail] | None = None,
) -> ParsedMessage:
    calls = tool_details or []
    return ParsedMessage(
        uuid=str(uuid),
        session_id=session_id,
        role=role,
        content=content,
        timestamp=to_dt(timestamp),
        cwd=cwd,
        tools_used=[c.name for c in calls],
        tool_details=calls,
        estimated_tokens=max(1, len(content) // 4) if content else 0,
    )
