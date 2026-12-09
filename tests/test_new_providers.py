"""Tests for the providers added for the expanded Sync Sources list.

Each test builds the on-disk shape the tool writes, then drives the provider's
``parse_session_file`` directly so the assertions stay independent of the host
machine's real data directories.
"""

import json
import sqlite3
from pathlib import Path

from spooling.providers import PROVIDER_REGISTRY, get_provider
from spooling.providers.claude_code import ClaudeCodeProvider
from spooling.providers.cline import ClineProvider, RooProvider
from spooling.providers.continue_dev import ContinueProvider
from spooling.providers.copilot_cli import CopilotCliProvider
from spooling.providers.crush import CrushProvider
from spooling.providers.cursor import CursorProvider
from spooling.providers.goose import GooseProvider
from spooling.providers.hermes import HermesProvider
from spooling.providers.zed import ZedProvider


def test_registry_has_new_sources():
    for type_id in (
        "hermes", "crush", "cline", "roo", "continue", "copilot-cli", "goose", "zed",
    ):
        assert type_id in PROVIDER_REGISTRY
        assert get_provider(type_id) is not None


def test_hermes_parses_sessions_and_tool_calls(tmp_path):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, "
        "started_at REAL, ended_at REAL, cwd TEXT, title TEXT, parent_session_id TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER)"
    )
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, "
        "timestamp REAL, reasoning TEXT, reasoning_content TEXT)"
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('s1','cli','gpt-4o',1700000000.0,1700000010.0,"
        "'/work/app','Demo',NULL,10,20)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES "
        "('s1','user','fix the build',1700000001.0)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES "
        "('s1','assistant','on it',?,1700000002.0)",
        (json.dumps([{"id": "c1", "function": {"name": "bash", "arguments": '{"command": "make"}'}}]),),
    )
    conn.commit()
    conn.close()

    sessions = HermesProvider().parse_session_file(db)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "s1"
    assert s.provider_id == "hermes"
    assert s.model == "gpt-4o"
    assert s.project == "app"
    assert s.title == "Demo"
    assert len(s.messages) == 2
    assert s.messages[1].tool_details[0].name == "Bash"
    assert s.source_key and s.source_version
    assert s.trace is not None


def test_crush_parses_introspected_schema(tmp_path):
    db = tmp_path / "crush.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT, title TEXT, cwd TEXT, created_at REAL, updated_at REAL, model TEXT)")
    conn.execute("CREATE TABLE messages (id TEXT, session_id TEXT, role TEXT, parts TEXT, created_at REAL)")
    conn.execute("INSERT INTO sessions VALUES ('x1','Refactor','/p/app',1700000000,1700000050,'claude')")
    conn.execute(
        "INSERT INTO messages VALUES ('m1','x1','user',?,1700000001)",
        (json.dumps([{"type": "text", "text": "hello"}]),),
    )
    conn.execute(
        "INSERT INTO messages VALUES ('m2','x1','assistant',?,1700000002)",
        (json.dumps([{"type": "text", "text": "hi"},
                     {"type": "tool_call", "name": "read", "input": {"file_path": "a.py"}}]),),
    )
    conn.commit()
    conn.close()

    sessions = CrushProvider().parse_session_file(db)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "x1"
    assert s.provider_id == "crush"
    assert len(s.messages) == 2
    assert s.messages[1].tool_details[0].name == "Read"


def _cline_task(root: Path, task_id: str, **meta):
    task = root / task_id
    task.mkdir(parents=True)
    history = [
        {"role": "user", "content": [{"type": "text", "text": "add a test"}]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "sure"},
            {"type": "tool_use", "id": "t1", "name": "write_to_file",
             "input": {"file_path": "test.py", "content": "assert True"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
    ]
    (task / "api_conversation_history.json").write_text(json.dumps(history))
    (task / "ui_messages.json").write_text(json.dumps([
        {"ts": 1700000000000, "type": "say", "say": "task", "text": "add a test"},
        {"ts": 1700000100000, "type": "say", "say": "completion_result", "text": "done"},
    ]))
    return task / "api_conversation_history.json"


def test_cline_and_roo(tmp_path):
    cline_file = _cline_task(tmp_path / "cline", "task-1")
    sessions = ClineProvider().parse_session_file(cline_file)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.provider_id == "cline"
    assert s.session_id == "cline-task-1"
    assert s.title == "add a test"
    assert s.started_at and s.ended_at
    assert any(m.tool_details for m in s.messages)

    roo_file = _cline_task(tmp_path / "roo", "task-2")
    sessions = RooProvider().parse_session_file(roo_file)
    assert len(sessions) == 1
    assert sessions[0].provider_id == "roo"
    assert sessions[0].session_id == "roo-task-2"


def test_continue(tmp_path):
    session = {
        "sessionId": "abc",
        "title": "Debug some tests",
        "workspaceDirectory": "/work/proj",
        "history": [
            {"message": {"role": "user", "content": "why failing?"}},
            {"message": {"role": "assistant",
                         "content": [{"type": "text", "text": "because the seed is stale"}]}},
        ],
    }
    f = tmp_path / "abc.json"
    f.write_text(json.dumps(session))
    sessions = ContinueProvider().parse_session_file(f)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "abc"
    assert s.provider_id == "continue"
    assert s.project == "proj"
    assert s.title == "Debug some tests"
    assert [m.role for m in s.messages] == ["user", "assistant"]


def test_copilot_cli(tmp_path):
    sess = tmp_path / "session-state" / "sess-1"
    sess.mkdir(parents=True)
    events = [
        {"type": "user_message", "timestamp": 1700000000, "data": {"content": "list files"}},
        {"type": "assistant_message", "timestamp": 1700000001, "data": {"content": "here you go"}},
    ]
    f = sess / "events.jsonl"
    f.write_text("\n".join(json.dumps(e) for e in events))
    sessions = CopilotCliProvider().parse_session_file(f)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "copilot-cli-sess-1"
    assert [m.role for m in s.messages] == ["user", "assistant"]


def test_goose_jsonl(tmp_path):
    sess = tmp_path / "sessions"
    sess.mkdir()
    f = sess / "s-1.jsonl"
    records = [
        {"id": "1", "role": "user", "created": 1700000000,
         "content": [{"type": "text", "text": "run the tests"}]},
        {"id": "2", "role": "assistant", "created": 1700000001,
         "content": [{"type": "toolRequest", "toolCall": {"value": {"name": "shell", "arguments": {"cmd": "pytest"}}}}]},
    ]
    f.write_text("\n".join(json.dumps(r) for r in records))
    sessions = GooseProvider().parse_session_file(f)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.provider_id == "goose"
    assert len(s.messages) == 2
    assert s.messages[1].tool_details[0].name == "Shell"


def test_zed_uncompressed_json(tmp_path):
    db = tmp_path / "threads.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE threads (id TEXT, summary TEXT, updated_at INTEGER, data TEXT)")
    payload = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
        ]
    }
    conn.execute(
        "INSERT INTO threads VALUES ('t1', ?, 1700000000000, ?)",
        (json.dumps({"title": "Greeting"}), json.dumps(payload)),
    )
    conn.commit()
    conn.close()
    sessions = ZedProvider().parse_session_file(db)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.session_id == "zed-t1"
    assert s.title == "Greeting"
    assert [m.role for m in s.messages] == ["user", "assistant"]


def test_cursor_cli_transcript(tmp_path):
    project = tmp_path / "projects" / "my-app" / "agent-transcripts" / "run-1"
    project.mkdir(parents=True)
    f = project / "run-1.jsonl"
    records = [
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "explain this"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "it does X"}]}},
    ]
    f.write_text("\n".join(json.dumps(r) for r in records))
    sessions = CursorProvider().parse_session_file(f)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.provider_id == "cursor"
    assert s.session_id == "cursor-cli-run-1"
    assert [m.role for m in s.messages] == ["user", "assistant"]


def test_claude_discovers_subagent_transcripts(tmp_path, monkeypatch):
    base = tmp_path / "projects"
    sub = base / "proj" / "11111111-aaaa-4bbb-8ccc-000000000001" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-deadbeef.jsonl").write_text(json.dumps({
        "type": "user", "uuid": "u1", "parentUuid": None, "isSidechain": True,
        "sessionId": "11111111-aaaa-4bbb-8ccc-000000000001",
        "timestamp": "2026-01-01T00:00:00Z", "cwd": "/work/proj",
        "message": {"role": "user", "content": "delegate this"},
    }))
    provider = ClaudeCodeProvider()
    files = provider.discover_session_files(base)
    assert any(f.name.startswith("agent-") for f in files)
    sessions = provider.parse_session_file(sub / "agent-deadbeef.jsonl")
    assert len(sessions) == 1
    assert sessions[0].session_id == "agent-deadbeef"
