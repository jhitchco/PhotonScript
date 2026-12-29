"""PS-325: mount power cycle through the web power switch. Everything here
talks to a fake switch (httpx.MockTransport); no test reaches a real one."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from photonscript.scheduler import mount_power as mp
from photonscript.scheduler import power_login as pl
from photonscript.shared.config import PhotonScriptConfig

USER, PW = "admin", "s3cret&pass#1"
NAMES = {1: "Telescope", 2: "Outlet 2", 3: "Cooler 1", 4: "Cooler 2",
         5: "Piggyback Flip-Flat", 6: "Outlet 6", 7: "USB Hub", 8: "Computer Host"}


class FakeSwitch:
    def __init__(self, names=None, off_error=None, on_errors=0, usb_ignores=False):
        self.names = names or NAMES
        self.on = {n: True for n in self.names}
        self.calls, self.logins = [], 0
        self.session = False
        self.off_error, self.on_errors, self.usb_ignores = off_error, on_errors, usb_ignores

    def login_page(self):
        return httpx.Response(200, text='<form action="login.tgi"><input type="hidden" '
                              'name="Challenge" value="Ch4ll&amp;enge"></form>')

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.raw_path.decode()
        if path == "/":
            return self.login_page()
        if path == "/login.tgi":
            self.logins += 1
            form = parse_qs(req.content.decode())
            want = hashlib.md5(("Ch4ll&enge" + USER + PW + "Ch4ll&enge").encode()).hexdigest()
            self.session = form["Username"] == [USER] and form["Password"] == [want]
            assert PW not in req.content.decode()
            return httpx.Response(200, text="ok")
        if not self.session:
            return self.login_page()
        if path == "/index.htm":
            rows = "".join(f"<tr><td>{n}</td><td>{v}</td><td><b>ON</b></td><td>"
                           f"<a href=outlet?{n}=OFF>Switch OFF</a></td><td>"
                           f"<a href=outlet?{n}=CCL>Cycle</a></td></tr>"
                           for n, v in self.names.items())
            return httpx.Response(200, text=f"<table><tr><td># Name</td></tr>{rows}</table>")
        self.calls.append(path)
        if path == "/outlet?1=OFF":
            if self.off_error:
                raise self.off_error
            self.on[1] = False
        elif path == "/outlet?1=ON":
            if self.on_errors:
                self.on_errors -= 1
                raise httpx.ConnectError("down")
            self.on[1] = True
        else:
            raise AssertionError(f"unexpected {path}")
        return httpx.Response(200, text="ok")

    def usb(self):
        return True if self.usb_ignores else self.on[1]


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def _cfg(tmp_path, **kw):
    kw = {"power_switch_url": "http://switch.test", "power_switch_user": USER,
          "power_switch_password": PW, **kw}
    return PhotonScriptConfig(_env_file=None, data_dir=str(tmp_path / "data"), **kw)


def _run(cfg, sw, fn=mp.cycle, **kw):
    ck = Clock()
    res = fn(cfg, switch_fn=lambda: mp.Switch(cfg, httpx.MockTransport(sw)),
             usb_fn=kw.pop("usb_fn", sw.usb), sleep=ck.sleep, clock=ck, **kw)
    return res, ck


class _Armer:
    def __init__(self, state="DISARMED"):
        self.state, self.plan = state, {}


async def _idle_seq(cfg):
    return {}


# ---------------------------------------------------------------- the cycle

def test_cycle_switches_only_outlet_1_and_turns_it_back_on(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch()
    res, ck = _run(cfg, sw)
    assert res["status"] == "ok" and res["usb_gone"] is True and res["usb_back"] is True
    assert sw.calls == ["/outlet?1=OFF", "/outlet?1=ON"]
    assert mp.OFF_S in ck.sleeps and mp.OFF_S >= 60
    assert not mp.pending_path(cfg).exists()


def test_pending_file_is_on_disk_before_the_outlet_goes_off(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch()
    seen = []

    def handler(req):
        if req.url.raw_path == b"/outlet?1=OFF":
            seen.append(mp.pending_path(cfg).exists())
        return sw(req)
    mp.cycle(cfg, switch_fn=lambda: mp.Switch(cfg, httpx.MockTransport(handler)),
             usb_fn=sw.usb, sleep=lambda s: None, clock=Clock())
    assert seen == [True]


def test_wrong_login_switches_nothing(tmp_path):
    cfg, sw = _cfg(tmp_path, power_switch_password="wrong"), FakeSwitch()
    res, _ = _run(cfg, sw)
    assert res["status"] == "not_switched" and "refused the login" in res["detail"]
    assert sw.calls == [] and sw.logins == 1          # no retries on a bad login
    assert not mp.pending_path(cfg).exists()


@pytest.mark.parametrize("names", [{**NAMES, 1: "Computer Host"},
                                   {k: v for k, v in NAMES.items() if k != 1}])
def test_outlet_1_must_be_the_telescope(tmp_path, names):
    sw = FakeSwitch(names=names)
    res, _ = _run(_cfg(tmp_path), sw)
    assert res["status"] == "not_switched" and sw.calls == []


def test_an_off_that_errors_still_ends_in_on(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch(off_error=httpx.ReadTimeout("slow"))
    res, _ = _run(cfg, sw)
    assert sw.calls == ["/outlet?1=OFF", "/outlet?1=ON"]
    assert res["status"] == "off_not_seen" and not mp.pending_path(cfg).exists()


def test_a_crash_while_waiting_still_ends_in_on(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch()

    def usb():
        if not sw.on[1]:
            raise RuntimeError("boom")
        return True
    res, _ = _run(cfg, sw, usb_fn=usb)
    assert sw.on[1] is True and res["status"] == "off_not_seen"


def test_on_is_retried(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch(on_errors=3)
    res, _ = _run(cfg, sw)
    assert res["status"] == "ok" and sw.on[1] is True
    assert sw.calls.count("/outlet?1=ON") == 4


def test_on_that_never_works_keeps_the_pending_file(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch(on_errors=99)
    res, _ = _run(cfg, sw)
    assert res["status"] == "still_off" and "turn outlet 1" in res["detail"]
    assert sw.calls.count("/outlet?1=ON") == mp.ON_TRIES
    assert mp.pending_path(cfg).exists()


def test_mount_that_never_left_usb_is_not_called_a_cycle(tmp_path):
    res, _ = _run(_cfg(tmp_path), FakeSwitch(usb_ignores=True))
    assert res["status"] == "off_not_seen" and "never left USB" in res["detail"]


def test_mount_that_does_not_come_back_is_said(tmp_path):
    sw = FakeSwitch()
    res, _ = _run(_cfg(tmp_path), sw, usb_fn=lambda: False)
    assert res["status"] == "on_not_seen" and sw.on[1] is True


def test_unreadable_usb_is_unknown_not_ok(tmp_path):
    res, _ = _run(_cfg(tmp_path), FakeSwitch(), usb_fn=lambda: None)
    assert res["status"] == "on_not_seen" and "could not say" in res["detail"]


def test_check_switches_nothing(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch()
    got = mp.check(cfg, lambda: mp.Switch(cfg, httpx.MockTransport(sw)))
    assert got == {"ok": True, "outlet": 1, "name": "Telescope"} and sw.calls == []


# ---------------------------------------------------------------- starting it

def _start(cfg, armer, action="cycle", job=None, seq=_idle_seq, sent=None):
    async def notify(c, msg, **k):
        (sent if sent is not None else []).append((msg, k))

    async def go():
        r = await mp.start(cfg, armer, action, job=job, seq_fn=seq, notify=notify)
        if mp._TASKS:
            await asyncio.gather(*mp._TASKS)
        return r
    return asyncio.run(go())


def _job(status="ok"):
    calls = []

    def job(cfg):
        calls.append(1)
        return {"action": "cycle", "status": status, "detail": "d", "started": "t"}
    job.calls = calls
    return job


@pytest.mark.parametrize("state", ["ARMED", "RUNNING", "PAUSED", "PAUSED_UNSAFE"])
def test_never_while_a_night_is_on(tmp_path, state):
    job = _job()
    r = _start(_cfg(tmp_path), _Armer(state), job=job)
    assert r["status"] == "refused" and state in r["detail"] and not job.calls
    assert not mp._LOCK.locked()


def test_never_while_nina_runs(tmp_path):
    async def seq(cfg):
        return {"NINA #1": ["M42"]}
    job = _job()
    assert _start(_cfg(tmp_path), _Armer(), job=job, seq=seq)["status"] == "refused"
    assert not job.calls


def test_start_runs_logs_and_unlocks(tmp_path):
    cfg, job = _cfg(tmp_path), _job()
    assert _start(cfg, _Armer(), job=job)["status"] == "started"
    assert job.calls and mp.last(cfg)["status"] == "ok"
    assert not mp._LOCK.locked() and not mp._NOW


def test_one_at_a_time(tmp_path):
    job = _job()
    with mp._LOCK:
        assert _start(_cfg(tmp_path), _Armer(), job=job)["status"] == "busy"
    assert not job.calls


def test_no_login_means_off(tmp_path):
    cfg, job = _cfg(tmp_path, power_switch_password=""), _job()
    assert _start(cfg, _Armer(), job=job)["status"] == "not_configured" and not job.calls


def test_pages_when_the_mount_is_left_off(tmp_path):
    sent = []
    _start(_cfg(tmp_path), _Armer(), job=_job("still_off"), sent=sent)
    assert len(sent) == 1 and sent[0][1]["priority"] == 1


def test_resume_turns_the_outlet_on_after_a_crash(tmp_path):
    cfg, sw = _cfg(tmp_path), FakeSwitch()
    sw.on[1] = False
    assert asyncio.run(mp.resume(cfg)) is None           # nothing pending
    mp.power_dir(cfg).mkdir(parents=True)
    mp.pending_path(cfg).write_text("{}")
    res = asyncio.run(mp.resume(cfg, job=lambda c: _run(c, sw, mp.power_on)[0]))
    assert res["status"] == "ok" and sw.calls == ["/outlet?1=ON"]
    assert not mp.pending_path(cfg).exists()


# ---------------------------------------------------------------- routes

@pytest.fixture
def client(tmp_path, monkeypatch):
    from photonscript.scheduler.routers import mount_power as r
    app = FastAPI()
    app.include_router(r.router)
    monkeypatch.setattr(r, "_cfg", lambda: _cfg(tmp_path))
    monkeypatch.setattr(r, "_armer", lambda: _Armer())
    monkeypatch.setattr(mp, "mount_on_usb", lambda: True)
    started = []

    async def start(cfg, armer, action):
        started.append(action)
        return {"status": "started", "action": action}
    monkeypatch.setattr(mp, "start", start)

    async def none(*a, **k):
        return None
    monkeypatch.setattr(mp, "blocked", none)
    c = TestClient(app)
    c.started = started
    return c


def test_post_needs_json_an_action_and_confirm(client):
    url = "/api/mount/power"
    assert client.post(url, content='{"action":"cycle","confirm":true}',
                       headers={"content-type": "text/plain"}).status_code == 415
    for body in ({}, [], {"action": "cycle"}, {"action": "cycle", "confirm": "yes"},
                 {"action": "off", "confirm": True}, {"action": 8, "confirm": True}):
        assert client.post(url, json=body).status_code == 400, body
    assert client.started == []
    assert client.post(url, json={"action": "cycle", "confirm": True}).status_code == 202
    assert client.started == ["cycle"]


def test_status_never_holds_the_login(client):
    r = client.get("/api/mount/power")
    assert r.json()["configured"] is True and PW not in r.text and USER not in r.text


def test_login_stays_out_of_logs_repr_config_page_and_ledger(tmp_path, caplog):
    from photonscript.scheduler.app import _CONFIG_FIELDS
    from photonscript.scheduler.settings_ledger import collect_photonscript
    cfg = _cfg(tmp_path)
    with caplog.at_level(logging.DEBUG):
        res, _ = _run(cfg, FakeSwitch(on_errors=2))
        asyncio.run(mp.run_job(cfg, lambda c: res)) if mp._LOCK.acquire(False) else None
    assert PW not in caplog.text and PW not in json.dumps(res) and PW not in repr(cfg)
    assert PW not in (mp.power_dir(cfg) / "log.jsonl").read_text()
    assert not [f for f in _CONFIG_FIELDS if "POWER_SWITCH" in f[1]]
    assert PW not in json.dumps(collect_photonscript(cfg)[0])


def test_wired_into_the_app_and_page():
    root = Path(mp.__file__).parent
    src = (root / "app.py").read_text(encoding="utf-8")
    assert "app.include_router(_mount_power_router.router)" in src
    assert "from photonscript.scheduler.mount_power import resume" in src
    assert 'id="mountPowerPanel"' in (root / "templates/system.html").read_text(encoding="utf-8")


def test_never_connects_or_moves_the_mount():
    src = Path(mp.__file__).read_text(encoding="utf-8")
    for word in ("TheSkyClient", "sky6RASCOM", "reconnect_mount", "FindHome"):
        assert word not in src


# ---------------------------------------------------------------- the login window

@pytest.mark.parametrize("pw", ["plain", "a#b c", "q\"u'o\\te", "$HOME %x% =", " lead"])
def test_save_login_changes_only_its_two_lines(tmp_path, pw):
    from dotenv import dotenv_values
    env = tmp_path / ".env"
    old = b"# keep\r\nPS_A=1\r\nPS_POWER_SWITCH_USER=''\r\nPS_B=\"x y\"\r\n"
    env.write_bytes(old)
    assert pl.save_login(env, "admin", pw) == (True, "Saved.")
    got = dotenv_values(env)
    assert got == {"PS_A": "1", "PS_POWER_SWITCH_USER": "admin", "PS_B": "x y",
                   "PS_POWER_SWITCH_PASSWORD": pw}
    assert env.read_bytes().startswith(b"# keep\r\nPS_A=1\r\n")
    assert [p.name for p in tmp_path.iterdir()] == [".env"]


@pytest.mark.parametrize("user,pw", [("", "x"), ("x", ""), ("a", "two\nlines"), ("a", "${HOME}x")])
def test_save_login_refuses_and_leaves_the_file(tmp_path, monkeypatch, user, pw):
    monkeypatch.setenv("HOME", "zz")
    env = tmp_path / ".env"
    env.write_bytes(b"PS_A=1\n")
    ok, msg = pl.save_login(env, user, pw)
    assert not ok and env.read_bytes() == b"PS_A=1\n"
    assert pw not in msg or not pw
    assert [p.name for p in tmp_path.iterdir()] == [".env"]
