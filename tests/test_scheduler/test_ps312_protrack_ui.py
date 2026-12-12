"""PS-312: ProTrack on / off through TheSky's own window (UI Automation).

TheSky's scripting has no ProTrack property (PS-250), so the helper drives
the two check boxes in the TPoint Module window. Pinned here, with a fake
runner (no TheSky, no PowerShell): the helper's output parsing, the
read-back rule (ok only when the read-back shows the state asked for), the
guards ("on" with an empty TPoint model, "off" during a night), a greyed box
reported and not forced, the endpoints, the auto-enable hook, and that the
PowerShell script only ever toggles the two named boxes.
"""
import asyncio
import json
import re
from datetime import datetime

from photonscript.scheduler import protrack_recheck as pr
from photonscript.scheduler import protrack_ui as pu
from photonscript.scheduler.routers import thesky as routes
from photonscript.shared.config import PhotonScriptConfig


def _cfg(tmp_path, **kw):
    kw.setdefault("data_dir", tmp_path / "data")
    kw.setdefault("nina_logs_dir", str(tmp_path / "ninalogs"))
    return PhotonScriptConfig(_env_file=None, **kw)


def _out(act="off", adj="off", en=True, ok=True, toggled=(), note="", windows=("TPoint",)):
    return json.dumps({
        "ok": ok, "running": True, "windows": list(windows), "toggled": list(toggled),
        "note": note, "boxes": [
            {"key": "activate", "name": "Activate ProTrack", "state": act, "enabled": en},
            {"key": "adjustments", "name": "Enable tracking adjustments", "state": adj,
             "enabled": en}]})


class _Runner:
    """Fake helper: `read` returns the stored state, `set` flips it to what
    was asked (unless greyed) and records the call."""
    def __init__(self, act="off", adj="off", greyed=False):
        self.state = [act, adj]
        self.greyed = greyed
        self.calls = []

    def __call__(self, cfg, action, want):
        self.calls.append((action, want))
        toggled = []
        if action == "set" and not self.greyed:
            for i, key in enumerate(("activate", "adjustments")):
                if self.state[i] != want:
                    self.state[i] = want
                    toggled.append(key)
        return _out(self.state[0], self.state[1], en=not self.greyed, toggled=toggled)


OK_MODEL = {"level": "ok", "line": "OK"}
NO_MODEL = {"level": "block", "line": "TPoint has no model"}


# ---- parse -----------------------------------------------------------------

def test_parse_on_off_and_unknown():
    assert pu.parse(_out("on", "on"))["protrack"] == "on"
    assert pu.parse(_out("on", "off"))["protrack"] == "off"
    assert pu.parse(_out("off", "off"))["protrack"] == "off"
    r = pu.parse(_out("unknown", "unknown"))
    assert r["protrack"] is None and r["activate"] is None


def test_parse_greyed_and_single_box_dict():
    r = pu.parse(_out("off", "off", en=False))
    assert r["greyed"] is True and r["protrack"] == "off"
    one = json.dumps({"ok": True, "running": True, "windows": [],
                      "boxes": {"key": "activate", "name": "Activate ProTrack",
                                "state": "on", "enabled": True}})
    r = pu.parse(one)       # PowerShell collapses a one item array to an object
    assert r["activate"] == "on" and r["adjustments"] is None and r["protrack"] is None


def test_parse_garbage_never_raises_and_is_not_ok():
    for raw in ("", "boom", "{not json", None):
        r = pu.parse(raw)
        assert r["ok"] is False and r["protrack"] is None and r["note"]


def test_parse_takes_the_last_json_line():
    raw = "WARNING: something\n" + _out("on", "on")
    assert pu.parse(raw)["protrack"] == "on"


# ---- read / set ---------------------------------------------------------------

def test_read_never_sets(tmp_path):
    run = _Runner("on", "on")
    r = pu.read_state(_cfg(tmp_path), runner=run)
    assert run.calls == [("read", "on")] and r["protrack"] == "on"


def test_set_on_reads_back_on(tmp_path):
    run = _Runner("off", "off")
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=run, preflight=OK_MODEL)
    assert r["ok"] and r["protrack"] == "on" and r["toggled"] == ["activate", "adjustments"]
    assert run.calls == [("set", "on")]


def test_set_on_already_on_changes_nothing(tmp_path):
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=_Runner("on", "on"),
                        preflight=OK_MODEL)
    assert r["ok"] and r["toggled"] == []


def test_greyed_boxes_are_reported_not_forced(tmp_path):
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=_Runner(greyed=True),
                        preflight=OK_MODEL)
    assert r["ok"] is False and r["greyed"] is True and r["protrack"] == "off"
    assert "greyed" in r["note"] and "tracks" in r["note"]


def test_wrong_read_back_is_not_ok(tmp_path):
    class Stuck(_Runner):
        def __call__(self, cfg, action, want):
            return _out("off", "off", ok=True)
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=Stuck(), preflight=OK_MODEL)
    assert r["ok"] is False and "read-back" in r["note"]


def test_no_window_is_not_ok_and_lists_what_was_seen(tmp_path):
    def run(cfg, action, want):
        return json.dumps({"ok": False, "running": True, "windows": ["TheSky", "Camera"],
                           "boxes": [], "note": "no ProTrack check boxes found"})
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=run, preflight=OK_MODEL)
    assert r["ok"] is False and r["protrack"] is None
    assert r["wanted"] == "on" and r["windows"] == ["TheSky", "Camera"]
    assert "open the" not in r["note"] and "no ProTrack check boxes" in r["note"]


def test_helper_crash_is_a_note_not_a_raise(tmp_path):
    def run(cfg, action, want):
        raise OSError("powershell missing")
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=run, preflight=OK_MODEL)
    assert r["ok"] is False and "powershell missing" in r["note"]


# ---- guards -----------------------------------------------------------------

def test_on_is_refused_with_an_empty_model(tmp_path):
    run = _Runner()
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=run, preflight=NO_MODEL)
    assert r["refused"] and not r["ok"] and run.calls == []
    assert "trails" in r["note"]


def test_on_is_refused_when_the_model_cannot_be_checked(tmp_path, monkeypatch):
    from photonscript.scheduler import tpoint_preflight as tp

    def boom(cfg, **kw):
        raise RuntimeError("files unreadable")
    monkeypatch.setattr(tp, "evaluate", boom)
    run = _Runner()
    r = pu.set_protrack(_cfg(tmp_path), True, "DISARMED", runner=run)
    assert r["refused"] and run.calls == [] and "files unreadable" in r["note"]


def test_off_is_refused_while_a_night_runs(tmp_path):
    for st in ("RUNNING", "WATCHING"):
        run = _Runner("on", "on")
        r = pu.set_protrack(_cfg(tmp_path), False, st, runner=run)
        assert r["refused"] and run.calls == []
    run = _Runner("on", "on")
    r = pu.set_protrack(_cfg(tmp_path), False, "DISARMED", runner=run)
    assert r["ok"] and r["protrack"] == "off"


def test_on_is_allowed_during_a_night(tmp_path):
    r = pu.set_protrack(_cfg(tmp_path), True, "RUNNING", runner=_Runner(), preflight=OK_MODEL)
    assert r["ok"] and r["protrack"] == "on"


# ---- the PowerShell script ----------------------------------------------------

def test_script_only_toggles_the_two_named_boxes():
    s = pu.PS_SCRIPT
    assert len(re.findall(r"\.Toggle\(\)", s)) == 1            # one call site
    assert "Toggle()" in s and "Select()" in s                 # tab select only
    assert "Activate\\s+ProTrack" in s and "Enable\\s+tracking\\s+adjustments" in s
    for bad in ("Invoke(", "SendKeys", "mouse_event", "SetCursorPos", "Stop-Process",
                "Start-Process", "Remove-Item", "Set-ItemProperty", "InvokePattern"):
        assert bad not in s, bad
    assert "if (-not $b.enabled) { continue }" in s            # greyed: never forced


# ---- endpoints ----------------------------------------------------------------

class _Req:
    def __init__(self, body):
        self._b = body

    async def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


def _routes(monkeypatch, tmp_path, runner, state="DISARMED", model=OK_MODEL):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(routes, "_armer_state", lambda: state)
    monkeypatch.setattr(pu, "default_runner", runner)
    from photonscript.scheduler import tpoint_preflight as tp
    monkeypatch.setattr(tp, "evaluate", lambda c, **k: model)


def _body(resp):
    return json.loads(resp.body) if hasattr(resp, "body") else resp


def test_endpoint_get_reads_only(monkeypatch, tmp_path):
    run = _Runner("on", "on")
    _routes(monkeypatch, tmp_path, run)
    r = asyncio.run(routes.api_thesky_protrack_ui_get())
    assert r["protrack"] == "on" and run.calls == [("read", "on")]


def test_endpoint_post_needs_a_real_boolean(monkeypatch, tmp_path):
    run = _Runner()
    _routes(monkeypatch, tmp_path, run)
    for body in (None, [], {}, {"on": "yes"}, {"on": 1}, ValueError("bad")):
        resp = asyncio.run(routes.api_thesky_protrack_ui_set(_Req(body)))
        assert resp.status_code == 400
    assert run.calls == []


def test_endpoint_post_on_and_refusal_status(monkeypatch, tmp_path):
    run = _Runner()
    _routes(monkeypatch, tmp_path, run)
    r = asyncio.run(routes.api_thesky_protrack_ui_set(_Req({"on": True})))
    assert r["ok"] and r["protrack"] == "on"
    _routes(monkeypatch, tmp_path, _Runner(), model=NO_MODEL)
    resp = asyncio.run(routes.api_thesky_protrack_ui_set(_Req({"on": True})))
    assert resp.status_code == 409 and _body(resp)["refused"] is True


# ---- auto-enable hook -----------------------------------------------------------

def test_auto_enable_default_is_off(tmp_path):
    assert _cfg(tmp_path).protrack_auto_enable is False


class _Armer:
    state = "RUNNING"
    guided = False

    def _use_guiding(self):
        return False


class _Mon:
    night = None
    rigs = {"rc16": {"mount_tracking": True, "tracked_tonight": True}}


def _tick(cfg, runner, monkeypatch, pushes):
    monkeypatch.setattr(pu, "default_runner", runner)
    from photonscript.scheduler import tpoint_preflight as tp
    monkeypatch.setattr(tp, "evaluate", lambda c, **k: OK_MODEL)

    def run(c, trig, armer_state=None):
        return {"row": {"protrack": "off", "status": "fail", "current": "OFF"}, "trigger": trig}

    async def notify(c, text, title="", kind=""):
        pushes.append((title, kind, text))

    monkeypatch.setattr(pr, "trigger_of", lambda rig, st: "tracking")
    monkeypatch.setattr(pr, "done_tonight", lambda c, n: False)
    return asyncio.run(pr.tick(cfg, _Armer(), _Mon(), now=datetime(2026, 12, 12, 2, 30),
                               run=run, notify=notify, state=pr.Recheck()))


def test_hook_off_keeps_the_old_push(tmp_path, monkeypatch):
    pushes = []
    run = _Runner()
    _tick(_cfg(tmp_path), run, monkeypatch, pushes)
    assert run.calls == [] and len(pushes) == 1 and pushes[0][1] == "act"


def test_hook_on_ticks_the_boxes_and_says_so(tmp_path, monkeypatch):
    pushes = []
    run = _Runner()
    res = _tick(_cfg(tmp_path, protrack_auto_enable=True), run, monkeypatch, pushes)
    assert run.calls == [("set", "on")] and res["auto_enable"]["ok"] is True
    assert len(pushes) == 1 and pushes[0][1] == "info" and "ON" in pushes[0][2]


def test_hook_on_but_greyed_still_pushes_the_problem(tmp_path, monkeypatch):
    pushes = []
    _tick(_cfg(tmp_path, protrack_auto_enable=True), _Runner(greyed=True), monkeypatch, pushes)
    assert len(pushes) == 1 and pushes[0][1] == "act" and "Auto-enable failed" in pushes[0][2]


# ---- command line ---------------------------------------------------------------

def _cli(monkeypatch, tmp_path, runner, args, armer_state="DISARMED", armer_error=None):
    from typer.testing import CliRunner

    import httpx

    from photonscript import cli
    from photonscript.scheduler import tpoint_files as tf
    from photonscript.scheduler import tpoint_preflight as tp
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli, "_config_for_repo", lambda *_a, **_k: cfg)
    monkeypatch.setattr(pu, "default_runner", runner)
    monkeypatch.setattr(tp, "evaluate", lambda c, **k: OK_MODEL)
    monkeypatch.setattr(tf, "stats", lambda c, l=None: {"ok": False, "note": "no files (test)"})
    monkeypatch.setattr(tf, "list_files", lambda c: {"roots": [], "files": []})

    class _Resp:
        def json(self):
            return {"state": armer_state}

    def fake_get(url, **kw):
        if armer_error:
            raise armer_error
        return _Resp()
    monkeypatch.setattr(httpx, "get", fake_get)
    return CliRunner().invoke(cli.app, ["protrack", *args])


def test_cli_read_prints_state_and_changes_nothing(monkeypatch, tmp_path):
    run = _Runner("on", "on")
    r = _cli(monkeypatch, tmp_path, run, ["read"])
    assert r.exit_code == 0 and "ProTrack: ON" in r.output and run.calls == [("read", "on")]
    assert "TPoint files" in r.output          # the model summary rides along


def test_cli_default_action_is_read(monkeypatch, tmp_path):
    run = _Runner()
    r = _cli(monkeypatch, tmp_path, run, [])
    assert r.exit_code == 0 and run.calls == [("read", "on")]


def test_cli_on_sets_and_exits_zero(monkeypatch, tmp_path):
    run = _Runner()
    r = _cli(monkeypatch, tmp_path, run, ["on"])
    assert r.exit_code == 0 and "ProTrack: ON" in r.output
    assert run.calls == [("read", "on"), ("set", "on")]


def test_cli_on_greyed_exits_nonzero_with_the_reason(monkeypatch, tmp_path):
    r = _cli(monkeypatch, tmp_path, _Runner(greyed=True), ["on"])
    assert r.exit_code == 1 and "greyed" in r.output


def test_cli_off_refused_while_a_night_runs(monkeypatch, tmp_path):
    run = _Runner("on", "on")
    r = _cli(monkeypatch, tmp_path, run, ["off"], armer_state="RUNNING")
    assert r.exit_code == 1 and run.calls == [] and "night runs" in r.output


def test_cli_off_needs_a_readable_armer_state_or_force(monkeypatch, tmp_path):
    run = _Runner("on", "on")
    r = _cli(monkeypatch, tmp_path, run, ["off"], armer_error=OSError("down"))
    assert r.exit_code == 2 and run.calls == []
    r = _cli(monkeypatch, tmp_path, run, ["off", "--force", "--no-mount"], armer_error=OSError("down"))
    assert r.exit_code == 0 and run.calls == [("set", "off")]


def test_cli_bad_action_and_json(monkeypatch, tmp_path):
    r = _cli(monkeypatch, tmp_path, _Runner(), ["sideways"])
    assert r.exit_code == 2
    r = _cli(monkeypatch, tmp_path, _Runner("on", "on"), ["read", "--json"])
    data = json.loads(r.output)
    assert data["protrack_ui"]["protrack"] == "on" and "tpoint" in data
