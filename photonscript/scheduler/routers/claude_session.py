"""PS-318: GET /api/claude-session, the scope Claude session's health.

deploy/claude-session-keepalive.ps1 (the "PhotonScript Claude Keepalive"
task, every 5 min) writes <data_dir>/claude_session/status.json; this serves
it with its age, so the desktop can tell "down" from "nobody is checking".
Read only.

    {"installed": bool, "up": bool | None, "stale": bool, "age_s": float,
     "checked_at", "last_seen_up", "down_since", "action", "note", "hold",
     "launches": [...], "alerted", ...}

installed=false: no status file yet (the task was never installed or never
ran). stale=true: the last check is over STALE_S old, so the task is not
running and "up" is old news.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter

router = APIRouter()

STALE_S = 15 * 60


def _cfg():
    from photonscript.scheduler.app import get_config
    return get_config()


def status_path(cfg) -> Path:
    return Path(getattr(cfg, "data_dir", ".")) / "claude_session" / "status.json"


def _parse(ts) -> Optional[datetime]:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def read_status(cfg, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    p = status_path(cfg)
    try:
        # PowerShell 5.1 writes UTF-8 with a BOM
        st = json.loads(p.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"installed": False, "up": None, "stale": True, "age_s": None,
                "path": str(p), "note": "no status yet: install the keepalive task "
                "(deploy/install-claude-keepalive.ps1)"}
    except (OSError, ValueError) as e:
        return {"installed": True, "up": None, "stale": True, "age_s": None,
                "path": str(p), "note": f"status unreadable: {type(e).__name__}"}
    if not isinstance(st, dict):
        st = {}
    checked = _parse(st.get("checked_at"))
    age = (now - checked).total_seconds() if checked else None
    down = _parse(st.get("down_since"))
    return {**st, "installed": True, "path": str(p), "age_s": age,
            "stale": age is None or age > STALE_S,
            "down_min": round((now - down).total_seconds() / 60, 1) if down else None}


@router.get("/api/claude-session")
async def api_claude_session():
    return read_status(_cfg())
