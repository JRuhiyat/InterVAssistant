"""Persistent per-session interview history manager for copilot-lite.

Stores one JSON file per session inside ``%APPDATA%\\copilot-lite\\history\\``
on Windows (or ``~/.copilot-lite/history/`` on non-Windows).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.config_manager import _atomic_write_json, get_config_dir

HISTORY_DIRNAME = "history"
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_VALID_STATUSES = {"ok", "error"}
_BASE64_IMAGE_RE = re.compile(r"data:image/[a-zA-Z0-9+.-]+;base64,[A-Za-z0-9+/=]+")


def format_capture_marker(width: int, height: int) -> str:
    """Return a lightweight text marker for screen-capture turns in history."""
    return f"[Screen Capture: {int(width)}x{int(height)}]"


def get_history_dir() -> Path:
    """Return the per-user interview history directory."""
    return get_config_dir() / HISTORY_DIRNAME


def _session_path(session_id: str) -> Path:
    clean_id = str(session_id or "").strip()
    if not clean_id or not _SAFE_SESSION_ID_RE.match(clean_id):
        raise ValueError(f"Invalid session ID: {session_id!r}")
    return get_history_dir() / f"{clean_id}.json"


def _normalize_profile_name(profile: str) -> str:
    text = str(profile or "Backend Q&A").strip()
    return text or "Backend Q&A"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def create_session(profile: str, provider: str) -> dict[str, Any]:
    """Create a new interview session file and return its dictionary."""
    history_dir = get_history_dir()
    history_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now()
    base_id = f"session_{now.strftime('%Y%m%d_%H%M%S')}"
    session_id = base_id
    counter = 2
    while (history_dir / f"{session_id}.json").exists():
        session_id = f"{base_id}_{counter}"
        counter += 1

    session: dict[str, Any] = {
        "id": session_id,
        "started_at": now.isoformat(timespec="seconds"),
        "profile": _normalize_profile_name(profile),
        "provider": str(provider or "").strip(),
        "entries": [],
    }
    _atomic_write_json(_session_path(session_id), session)
    return session


def append_entry(
    session_id: str,
    question: str,
    answer: str,
    status: str = "ok",
) -> dict[str, Any]:
    """Atomically append a Q&A entry to an existing session JSON file."""
    clean_status = str(status or "").strip().lower()
    if clean_status not in _VALID_STATUSES:
        raise ValueError(f"Invalid entry status {status!r}; expected 'ok' or 'error'.")

    path = _session_path(session_id)
    if not path.is_file():
        raise FileNotFoundError(f"Session file not found: {session_id}")

    session = load_session(session_id)
    entries = session.get("entries")
    if not isinstance(entries, list):
        entries = []
        session["entries"] = entries

    clean_question = _BASE64_IMAGE_RE.sub("[Screen Capture]", str(question))
    clean_answer = _BASE64_IMAGE_RE.sub("[Image omitted]", str(answer))
    entry = {
        "timestamp": _now_iso(),
        "question": clean_question,
        "answer": clean_answer,
        "status": clean_status,
    }
    entries.append(entry)
    _atomic_write_json(path, session)
    return entry


def load_session(session_id: str) -> dict[str, Any]:
    """Load a full session record by ID."""
    path = _session_path(session_id)
    if not path.is_file():
        raise FileNotFoundError(f"Session not found: {session_id}")

    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid session JSON in {path.name}.")

    data.setdefault("id", session_id)
    data.setdefault("started_at", "")
    data.setdefault("profile", "Backend Q&A")
    data.setdefault("provider", "")
    if not isinstance(data.get("entries"), list):
        data["entries"] = []
    return data


def list_sessions() -> list[dict[str, Any]]:
    """Return session summaries sorted newest first."""
    history_dir = get_history_dir()
    if not history_dir.is_dir():
        return []

    summaries: list[dict[str, Any]] = []
    for path in history_dir.glob("*.json"):
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                continue
        except (OSError, json.JSONDecodeError, ValueError):
            continue

        entries = data.get("entries")
        entry_count = len(entries) if isinstance(entries, list) else 0
        summaries.append(
            {
                "id": str(data.get("id") or path.stem),
                "started_at": str(data.get("started_at") or ""),
                "profile": str(data.get("profile") or "Backend Q&A"),
                "provider": str(data.get("provider") or ""),
                "entry_count": entry_count,
            }
        )

    summaries.sort(key=lambda s: (s["started_at"], s["id"]), reverse=True)
    return summaries


def delete_session(session_id: str) -> bool:
    """Delete a saved session file by ID. Returns True if a file was removed."""
    try:
        path = _session_path(session_id)
    except ValueError:
        return False

    if not path.is_file():
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False
