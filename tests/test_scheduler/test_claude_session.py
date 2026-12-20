"""PS-318: GET /api/claude-session (routers/claude_session.py) and the
keepalive scripts' shape. The PowerShell itself was run by hand with
-DryRun (no claude window is ever opened by the suite)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from photonscript.scheduler.routers import claude_session as cs
from photonscript.shared.config import PhotonScriptConfig

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 20, 15, 0, 0, tzinfo=timezone.utc)


def _cfg(tmp_path):
    return PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path / "data"))


def _write(cfg, st: dict, bom=True):
    p = cs.status_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(("\ufeff" if bom else "") + json.dumps(st), encoding="utf-8")


def _z(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_no_status_file_means_not_installed(tmp_path):
    r = cs.read_status(_cfg(tmp_path), NOW)
    assert r["installed"] is False and r["up"] is None and r["stale"] is True


def test_fresh_up_status_with_a_bom(tmp_path):
    cfg = _cfg(tmp_path)
    _write(cfg, {"checked_at": _z(NOW - timedelta(minutes=3)), "up": True,
                 "pids": [123], "down_since": None})
    r = cs.read_status(cfg, NOW)
    assert r["up"] is True and r["stale"] is False and r["age_s"] == 180
    assert r["down_min"] is None


def test_down_reports_minutes_down(tmp_path):
    cfg = _cfg(tmp_path)
    _write(cfg, {"checked_at": _z(NOW), "up": False, "action": "throttled",
                 "down_since": _z(NOW - timedelta(minutes=22))}, bom=False)
    r = cs.read_status(cfg, NOW)
    assert r["up"] is False and r["down_min"] == 22.0 and r["action"] == "throttled"


def test_old_check_is_stale(tmp_path):
    cfg = _cfg(tmp_path)
    _write(cfg, {"checked_at": _z(NOW - timedelta(minutes=40)), "up": True})
    assert cs.read_status(cfg, NOW)["stale"] is True


def test_garbage_is_unreadable_not_a_crash(tmp_path):
    cfg = _cfg(tmp_path)
    p = cs.status_path(cfg)
    p.parent.mkdir(parents=True)
    p.write_text("{nope", encoding="utf-8")
    r = cs.read_status(cfg, NOW)
    assert r["installed"] is True and r["up"] is None and "unreadable" in r["note"]


def test_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from photonscript.scheduler import app as app_mod
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(app_mod, "get_config", lambda: cfg)
    _write(cfg, {"checked_at": _z(datetime.now(timezone.utc)), "up": True})
    r = TestClient(app_mod.app).get("/api/claude-session")
    assert r.status_code == 200 and r.json()["up"] is True and r.json()["stale"] is False


@pytest.mark.parametrize("name", ["claude-session-keepalive.ps1",
                                  "install-claude-keepalive.ps1"])
def test_scripts_are_ascii_and_credential_free(name):
    text = (REPO / "deploy" / name).read_text(encoding="utf-8")
    assert text.isascii()
    low = text.lower()
    for bad in ("get-credential", "convertto-securestring", "-password", "apikey"):
        assert bad not in low


def test_keepalive_matches_the_reboot_recovery_launch():
    ka = (REPO / "deploy" / "claude-session-keepalive.ps1").read_text(encoding="utf-8")
    rr = (REPO / "deploy" / "reboot-recovery.ps1").read_text(encoding="utf-8")
    for s in ('"scope pc - image the sky"', "--remote-control", "--continue"):
        assert s in ka and s in rr
    assert "MaxLaunchesPerHour" in ka and "HOLD" in ka
