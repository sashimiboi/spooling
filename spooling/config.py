"""Configuration for Spooling."""

import os
import sys
from pathlib import Path

# Legacy session data directory (JSONL-format sessions)
SESSIONS_DIR = Path.home() / ".sessions"
SESSIONS_PROJECTS_DIR = SESSIONS_DIR / "projects"

# Snowflake Cortex Code data directory.
CORTEX_DIR = Path.home() / ".snowflake" / "cortex"
CORTEX_CONVERSATIONS_DIR = CORTEX_DIR / "conversations"

# opencode (sst/opencode) data directory. Single SQLite DB at
# ~/.local/share/opencode/opencode.db
OPENCODE_DIR = Path.home() / ".local" / "share" / "opencode"
OPENCODE_DB = OPENCODE_DIR / "opencode.db"

# Hermes agent. Single SQLite DB with ``sessions`` and ``messages`` tables.
HERMES_DIR = Path(os.getenv("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
HERMES_DB = HERMES_DIR / "state.db"

# Crush (charmbracelet/crush). Projects are registered in projects.json and
# each project's history lives in its own crush.db.
CRUSH_DIR = Path(os.getenv("CRUSH_HOME", str(Path.home() / ".local" / "share" / "crush"))).expanduser()

# Goose (block/goose). JSONL session transcripts under ~/.local/share/goose.
GOOSE_DIR = Path(os.getenv("GOOSE_HOME", str(Path.home() / ".local" / "share" / "goose"))).expanduser()

# Continue (continuedev). JSON sessions under ~/.continue/sessions.
CONTINUE_DIR = Path(os.getenv("CONTINUE_GLOBAL_DIR", str(Path.home() / ".continue"))).expanduser()

# GitHub Copilot CLI. Events under ~/.copilot/session-state/<id>/events.jsonl.
COPILOT_CLI_DIR = Path(os.getenv("COPILOT_HOME", str(Path.home() / ".copilot"))).expanduser()

# Cursor CLI agent transcripts under ~/.cursor/projects/.../agent-transcripts.
CURSOR_HOME = Path(os.getenv("CURSOR_HOME", str(Path.home() / ".cursor"))).expanduser()


def _vscode_user_dir() -> Path:
    """Platform-specific VS Code ``User`` directory (hosts extension storage)."""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "Code" / "User"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    return Path.home() / ".config" / "Code" / "User"


VSCODE_USER_DIR = _vscode_user_dir()
VSCODE_GLOBAL_STORAGE = VSCODE_USER_DIR / "globalStorage"


def _zed_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Zed"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "Zed"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "zed"


ZED_DIR = _zed_dir()


def app_support_bases(app_name: str) -> list[Path]:
    """Candidate base dirs for VS Code-fork apps across OSes."""
    home = Path.home()
    bases = []
    if sys.platform == "darwin":
        bases += [
            home / "Library" / "Application Support" / app_name / "User",
            home / ".config" / app_name / "User",
        ]
    elif sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        bases += [
            appdata / app_name / "User",
            home / ".config" / app_name / "User",
        ]
    else:
        bases += [
            home / ".config" / app_name / "User",
            home / ".var" / "app" / f"com.{app_name.lower()}.{app_name}" / "config" / app_name / "User",
        ]
    # always include the other common locations as fallbacks
    for p in [
        home / "Library" / "Application Support" / app_name / "User",
        home / ".config" / app_name / "User",
    ]:
        if p not in bases:
            bases.append(p)
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        p = appdata / app_name / "User"
        if p not in bases:
            bases.append(p)
    return bases

# ---------------------------------------------------------------------------
# SQLite database path
# ---------------------------------------------------------------------------
# XDG-style on Linux/macOS: ~/.local/share/spooling/spooling.db
# Windows:                   %APPDATA%\spooling\spooling.db
# Override with SPOOLING_DB env var.

def _default_db_path() -> Path:
    if env := os.getenv("SPOOLING_DB"):
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path.home() / ".local" / "share"
    return base / "spooling" / "spooling.db"

DB_PATH: Path = _default_db_path()

# Embeddings
EMBEDDING_MODEL = os.getenv("SPOOLING_EMBEDDING_MODEL", "all-MiniLM-L6-v2")
EMBEDDING_DIM = 384
CHUNK_SIZE = 500  # chars per chunk for embedding

# Server
UI_HOST = os.getenv("SPOOLING_UI_HOST", "127.0.0.1")
UI_PORT = int(os.getenv("SPOOLING_UI_PORT", "3001"))

# Token estimation (rough heuristic: ~4 chars per token)
CHARS_PER_TOKEN = 4

# Default model pricing per 1M tokens (input, output)
DEFAULT_PRICING = (3.0, 15.0)

# Known model pricing overrides; falls back to LiteLLM pricing API otherwise.
MODEL_PRICING: dict[str, tuple[float, float]] = {}
