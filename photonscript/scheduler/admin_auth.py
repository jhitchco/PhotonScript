"""PS-316: one token check for the scope's admin API (/api/admin/*).

The token is PS_ADMIN_TOKEN, or PS_REMOTE_CLI_TOKEN when no admin token is
set (so the desktop's existing .env works on day one). It travels only in
the X-PhotonScript-Token header. Every admin call, allowed or refused, is
appended to <data_dir>/admin/audit.jsonl with the caller's address and its
Tailscale login when tailscale serve adds one. A caller that sends a wrong
token 10 times inside a minute is refused with 429 for the rest of that
minute.

The dashboard's own write routes (/api/config, /api/arm, ...) are not
behind this check: the browser dashboard posts to them without a token, and
the PS-60 firewall keeps :8100 to the tailnet and localhost.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Header, HTTPException, Request

logger = logging.getLogger("photonscript.admin")

TOKEN_HEADER = "X-PhotonScript-Token"
MIN_TOKEN_LEN = 16
FAIL_WINDOW_S = 60.0
FAIL_MAX = 10

_LOCK = threading.Lock()
_FAILS: dict[str, list[float]] = {}


def _cfg():
    from photonscript.scheduler.app import get_config
    return get_config()


def configured_tokens(cfg) -> list[tuple[str, str]]:
    """[(kind, token)] usable for admin calls: the admin token when set (16+
    characters), else the remote CLI token."""
    admin = str(getattr(cfg, "admin_token", "") or "").strip()
    if len(admin) >= MIN_TOKEN_LEN:
        return [("admin", admin)]
    cli = str(getattr(cfg, "remote_cli_token", "") or "").strip()
    if len(cli) >= MIN_TOKEN_LEN:
        return [("remote_cli", cli)]
    return []


def check(cfg, given: str) -> tuple[bool, int, str, Optional[str]]:
    """(ok, status, detail, kind) for a presented token."""
    toks = configured_tokens(cfg)
    if not toks:
        return (False, 403, "admin API is off: set PS_ADMIN_TOKEN (or "
                "PS_REMOTE_CLI_TOKEN), 16+ characters, in the scope PC's .env and "
                "restart PhotonScript", None)
    g = str(given or "").strip().encode()
    for kind, tok in toks:
        if g and hmac.compare_digest(tok.encode(), g):
            return True, 200, "", kind
    return False, 401, f"missing or wrong {TOKEN_HEADER} header", None


def client_info(request: Request) -> dict:
    h = request.headers
    return {"ip": request.client.host if request.client else None,
            "forwarded_for": h.get("x-forwarded-for"),
            "tailscale_user": h.get("tailscale-user-login")}


def audit_path(cfg) -> Path:
    return Path(getattr(cfg, "data_dir", ".")) / "admin" / "audit.jsonl"


def audit(cfg, rec: dict) -> None:
    line = json.dumps({"t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       **rec}, default=str)
    p = audit_path(cfg)
    try:
        with _LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError as e:
        logger.warning("admin audit not written: %s", e)


def read_audit(cfg, limit: int = 100) -> list[dict]:
    """Newest first."""
    try:
        lines = audit_path(cfg).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
        if len(out) >= limit:
            break
    return out


def _rate_limited(key: str, now: float) -> bool:
    with _LOCK:
        recent = [t for t in _FAILS.get(key, []) if now - t < FAIL_WINDOW_S]
        _FAILS[key] = recent
        return len(recent) >= FAIL_MAX


def _note_fail(key: str, now: float) -> None:
    with _LOCK:
        _FAILS.setdefault(key, []).append(now)


def reset_rate_limit() -> None:
    with _LOCK:
        _FAILS.clear()


async def require_admin(request: Request,
                        x_photonscript_token: Optional[str] = Header(None)) -> dict:
    """FastAPI dependency: the caller's info (with "token": kind) when the
    token checks out; HTTPException 401 / 403 / 429 otherwise. Audits both."""
    cfg = _cfg()
    who = client_info(request)
    key = who.get("forwarded_for") or who.get("ip") or "?"
    now = time.monotonic()
    rec = {**who, "method": request.method, "path": request.url.path}
    if _rate_limited(key, now):
        audit(cfg, {**rec, "event": "refused", "status_code": 429})
        raise HTTPException(status_code=429, detail="too many wrong tokens; wait a minute",
                            headers={"Retry-After": str(int(FAIL_WINDOW_S))})
    ok, status, detail, kind = check(cfg, x_photonscript_token or "")
    if not ok:
        if status == 401:
            _note_fail(key, now)
        audit(cfg, {**rec, "event": "refused", "status_code": status})
        raise HTTPException(status_code=status, detail=detail)
    audit(cfg, {**rec, "event": "allowed", "token": kind})
    return {**who, "token": kind}
