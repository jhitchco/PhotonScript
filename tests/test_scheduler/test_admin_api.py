"""PS-316 / PS-317: the token-checked admin API (scheduler/admin_auth.py,
routers/admin.py). Nothing here restarts anything or runs schtasks: the
exit and subprocess seams are replaced."""
from __future__ import annotations

import json

import pytest

from photonscript.scheduler import admin_auth as aa
from photonscript.scheduler.routers import admin as adm
from photonscript.shared.config import PhotonScriptConfig

CLI_TOKEN = "c" * 32
ADMIN_TOKEN = "a" * 32
H = {"X-PhotonScript-Token": CLI_TOKEN}

SCHTASKS_CSV = (
    '"HostName","TaskName","Next Run Time","Status","Logon Mode","Last Run Time",'
    '"Last Result","Author","Task To Run","Start In","Comment",'
    '"Scheduled Task State","Idle Time","Power Management","Run As User",'
    '"Delete Task If Not Rescheduled","Stop Task If Runs X Hours and X Mins",'
    '"Schedule","Schedule Type"\r\n'
    '"SCOPE","\\PhotonScript","N/A","Running","Interactive only","12/18/2026 4:10:30 PM",'
    '"267009","jeremy","powershell -File run-photonscript.ps1","","","Enabled","","",'
    '"jeremy","","","","At logon time"\r\n'
    '"HostName","TaskName","Next Run Time","Status","Logon Mode","Last Run Time",'
    '"Last Result","Author","Task To Run","Start In","Comment",'
    '"Scheduled Task State","Idle Time","Power Management","Run As User",'
    '"Delete Task If Not Rescheduled","Stop Task If Runs X Hours and X Mins",'
    '"Schedule","Schedule Type"\r\n'
    '"SCOPE","\\Microsoft\\Windows\\Defrag\\ScheduledDefrag","N/A","Ready","","",'
    '"0","","defrag","","","Enabled","","","SYSTEM","","","",""\r\n'
)


def _cfg(tmp_path, cli=CLI_TOKEN, admin=""):
    return PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path / "data"),
                              remote_cli_token=cli, admin_token=admin)


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from photonscript.scheduler import app as app_mod
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(app_mod, "get_config", lambda: cfg)
    state = {"armer": "IDLE", "jobs": [], "sup": 1234, "exits": 0, "runs": [],
             "rc": 0, "stdout": ""}
    monkeypatch.setattr(adm, "_armer_state", lambda: state["armer"])
    monkeypatch.setattr(adm, "_grading_jobs", lambda: state["jobs"])
    monkeypatch.setattr(adm, "_supervisor_pid", lambda c: state["sup"])

    def fake_exit(delay_s=0.5):
        state["exits"] += 1
    monkeypatch.setattr(adm, "_schedule_exit", fake_exit)

    def fake_run(argv, timeout_s):
        state["runs"].append(argv)
        return {"rc": state["rc"], "stdout": state["stdout"], "stderr": ""}
    monkeypatch.setattr(adm, "_run", fake_run)
    aa.reset_rate_limit()
    c = TestClient(app_mod.app)
    c.cfg, c.state = cfg, state
    yield c
    aa.reset_rate_limit()


# ------------------------------------------------------------- auth
def test_no_token_configured_is_off(api):
    api.cfg.remote_cli_token = ""
    r = api.get("/api/admin/whoami", headers=H)
    assert r.status_code == 403 and "PS_ADMIN_TOKEN" in r.json()["detail"]


def test_missing_and_wrong_token_401(api):
    assert api.get("/api/admin/whoami").status_code == 401
    assert api.get("/api/admin/whoami",
                   headers={"X-PhotonScript-Token": "x" * 32}).status_code == 401


def test_remote_cli_token_works_until_an_admin_token_is_set(api):
    r = api.get("/api/admin/whoami", headers=H)
    assert r.status_code == 200 and r.json()["token"] == "remote_cli"
    api.cfg.admin_token = ADMIN_TOKEN
    assert api.get("/api/admin/whoami", headers=H).status_code == 401
    r = api.get("/api/admin/whoami", headers={"X-PhotonScript-Token": ADMIN_TOKEN})
    assert r.status_code == 200 and r.json()["token"] == "admin"


def test_short_admin_token_is_ignored(tmp_path):
    cfg = _cfg(tmp_path, admin="short")
    assert aa.configured_tokens(cfg) == [("remote_cli", CLI_TOKEN)]


def test_wrong_tokens_are_rate_limited(api):
    bad = {"X-PhotonScript-Token": "x" * 32}
    for _ in range(aa.FAIL_MAX):
        assert api.get("/api/admin/whoami", headers=bad).status_code == 401
    r = api.get("/api/admin/whoami", headers=H)
    assert r.status_code == 429 and r.headers.get("retry-after")


def test_every_call_is_audited_without_the_token(api):
    api.get("/api/admin/whoami", headers=H)
    api.get("/api/admin/whoami")
    rows = aa.read_audit(api.cfg)
    assert [r["event"] for r in rows] == ["refused", "allowed"]
    raw = aa.audit_path(api.cfg).read_text(encoding="utf-8")
    assert CLI_TOKEN not in raw
    r = api.get("/api/admin/audit", headers=H)
    assert r.status_code == 200 and len(r.json()["entries"]) >= 2


# ------------------------------------------------------------- restart
@pytest.mark.parametrize("state", ["IDLE", "ARMED", "PAUSED_OPERATOR",
                                   "PAUSED_UNSAFE", "COMPLETE"])
def test_restart_goes_ahead_even_when_armed_or_paused(api, state):
    api.state["armer"] = state
    r = api.post("/api/admin/service/restart", headers=H, json={})
    assert r.status_code == 200, r.text
    assert api.state["exits"] == 1
    from photonscript.shared import supervisor as sv
    assert sv.restart_path(api.cfg).exists()   # the supervisor restarts it


@pytest.mark.parametrize("state", ["RUNNING", "WATCHING"])
def test_restart_mid_sequence_needs_force(api, state):
    api.state["armer"] = state
    r = api.post("/api/admin/service/restart", headers=H, json={})
    assert r.status_code == 409 and "force" in r.json()["detail"]
    assert api.state["exits"] == 0
    r = api.post("/api/admin/service/restart", headers=H, json={"force": True})
    assert r.status_code == 200 and api.state["exits"] == 1


def test_restart_with_a_grading_job_needs_force(api):
    api.state["jobs"] = ["regrade 2026-12-19"]
    assert api.post("/api/admin/service/restart", headers=H).status_code == 409
    assert api.post("/api/admin/service/restart", headers=H,
                    json={"force": True}).status_code == 200


def test_restart_without_a_supervisor_is_refused_even_with_force(api):
    api.state["sup"] = None
    r = api.post("/api/admin/service/restart", headers=H, json={"force": True})
    assert r.status_code == 409 and "supervisor" in r.json()["detail"]
    assert api.state["exits"] == 0


def test_restart_needs_the_token(api):
    assert api.post("/api/admin/service/restart").status_code == 401
    assert api.state["exits"] == 0


# ------------------------------------------------------------- logs, state
def test_logs_fixed_sources_only(api, tmp_path):
    logs = tmp_path / "data" / "logs"
    logs.mkdir(parents=True)
    (logs / "wrapper.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    r = api.get("/api/admin/logs", params={"source": "wrapper", "lines": 2}, headers=H)
    assert r.status_code == 200 and r.json()["lines"] == ["two", "three"]
    r = api.get("/api/admin/logs", params={"source": "supervisor"}, headers=H)
    assert r.json()["missing"] is True
    r = api.get("/api/admin/logs", params={"source": "../../.env"}, headers=H)
    assert r.status_code == 400


def test_update_state(api, tmp_path):
    from photonscript.shared import updater
    p = updater.state_path(api.cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"status": "good"}), encoding="utf-8")
    r = api.get("/api/admin/update-state", headers=H)
    assert r.json()["state"] == {"status": "good"}


# ------------------------------------------------------------- tasks
def test_parse_schtasks_skips_microsoft_and_repeated_headers():
    rows = adm.parse_schtasks_csv(SCHTASKS_CSV)
    assert [r["name"] for r in rows] == ["\\PhotonScript"]
    assert rows[0]["status"] == "Running" and rows[0]["enabled"] == "Enabled"


def test_tasks_list(api):
    api.state["stdout"] = SCHTASKS_CSV
    r = api.get("/api/admin/tasks", headers=H)
    assert r.status_code == 200 and r.json()["tasks"][0]["name"] == "\\PhotonScript"
    assert api.state["runs"][-1][:2] == ["schtasks", "/query"]


@pytest.mark.parametrize("action,tail", [
    ("run", ["/run", "/tn", "PhotonScript"]),
    ("end", ["/end", "/tn", "PhotonScript"]),
    ("enable", ["/change", "/tn", "PhotonScript", "/enable"]),
    ("disable", ["/change", "/tn", "PhotonScript", "/disable"]),
])
def test_task_actions(api, action, tail):
    r = api.post("/api/admin/tasks/action", headers=H,
                 json={"name": "PhotonScript", "action": action})
    assert r.status_code == 200, r.text
    assert api.state["runs"][-1] == ["schtasks", *tail]


@pytest.mark.parametrize("name,action", [
    ("PhotonScript", "delete"), ("a&b", "run"), ("..\\x", "run"),
    ("\\Microsoft\\Windows\\Defrag\\ScheduledDefrag", "disable"), ("", "run")])
def test_task_action_rejects_junk(api, name, action):
    r = api.post("/api/admin/tasks/action", headers=H, json={"name": name, "action": action})
    assert r.status_code == 400 and api.state["runs"] == []


def test_task_install_runs_only_repo_install_scripts(api):
    r = api.post("/api/admin/tasks/install", headers=H,
                 json={"script": "install-autostart.ps1", "args": ["-DryRun"]})
    assert r.status_code == 200, r.text
    argv = api.state["runs"][-1]
    assert argv[0] == "powershell.exe" and argv[-2].endswith("install-autostart.ps1")
    assert argv[-1] == "-DryRun"
    for bad in ("run-photonscript.ps1", "..\\install-x.ps1", "install-nope.ps1",
                "install-x.ps1; calc"):
        r = api.post("/api/admin/tasks/install", headers=H, json={"script": bad})
        assert r.status_code == 400, bad
    r = api.post("/api/admin/tasks/install", headers=H,
                 json={"script": "install-autostart.ps1", "args": ["a\nb"]})
    assert r.status_code == 400


def test_task_install_failure_is_502(api):
    api.state["rc"] = 1
    r = api.post("/api/admin/tasks/install", headers=H,
                 json={"script": "install-autostart.ps1"})
    assert r.status_code == 502 and r.json()["ok"] is False
