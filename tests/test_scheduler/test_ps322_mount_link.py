"""PS-322: no imaging while NINA #1 has no mount.

2026-12-11 to 12-25: seven nights where the mount connect failed at pre-config
and both cameras still shot all night. Everything here runs on fakes: the
suite also runs on the scope PC, next to the real NINA and TheSky.
"""
import asyncio
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from photonscript.scheduler import armer as armer_mod
from photonscript.scheduler import mount_link as ml
from photonscript.shared.config import PhotonScriptConfig

NOW = datetime(2026, 12, 19, 1, 14, 24)
ERR = "Object reference not set to an instance of an object."


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.delenv("PS_MOUNT_LINK_MODE", raising=False)

    def never(*_a, **_k):
        pytest.fail("a test reached the real TheSky")
    monkeypatch.setattr(ml, "restart_thesky", never)

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(ml, "_sleep", no_sleep)


def _cfg(tmp_path, **kw):
    return PhotonScriptConfig(_env_file=None, data_dir=tmp_path / "data", **kw)


class World:
    """NINA #1's mount and TheSky. answers: one per connect, the last repeats."""

    def __init__(self, answers, restart=(True, "TheSky was restarted"), safe=True):
        self.answers, self.restart_ans, self.safe_ans = list(answers), restart, safe
        self.connects = self.restarts = 0
        self.pages = []

    async def connect(self, _cfg, _armer):
        a = self.answers[min(self.connects, len(self.answers) - 1)]
        self.connects += 1
        return a, "" if a else ERR

    async def restart(self, _cfg):
        self.restarts += 1
        return self.restart_ans

    async def safe(self, _cfg):
        return self.safe_ans

    async def notify(self, _cfg, msg, **kw):
        self.pages.append((kw["priority"], msg))

    def before(self, cfg, mem, now=NOW, night="2026-12-18"):
        return asyncio.run(ml.before_dispatch(
            cfg, None, mem, night=night, now=now, connect_fn=self.connect,
            restart_fn=self.restart, safe_fn=self.safe, notify=self.notify))


# ------------------------------------------------------------------ before a dispatch

def test_a_normal_night_only_connects(tmp_path):
    w = World([True])
    assert w.before(_cfg(tmp_path), {})["state"] == "ok"
    assert (w.connects, w.restarts, w.pages) == (1, 0, [])


def test_a_thesky_restart_that_helps_starts_the_night(tmp_path):
    w = World([False, True])
    assert w.before(_cfg(tmp_path), {})["state"] == "recovered"
    assert w.restarts == 1 and [p for p, _ in w.pages] == [0]


def test_still_no_mount_holds_and_pages_once_an_hour(tmp_path):
    w, mem = World([False]), {}
    rec = w.before(_cfg(tmp_path), mem)
    assert rec["state"] == "held" and ERR in rec["detail"]
    assert "Neither camera is started" in rec["detail"] and "Telescope > Connect" in rec["detail"]
    for m in (5, 10, 55):
        assert w.before(_cfg(tmp_path), mem, NOW + timedelta(minutes=m))["state"] == "held"
    assert w.restarts == 1 and [p for p, _ in w.pages] == [1]
    w.before(_cfg(tmp_path), mem, NOW + timedelta(minutes=60))
    assert len(w.pages) == 2
    w.before(_cfg(tmp_path), mem, NOW + timedelta(days=1), night="2026-12-19")
    assert w.restarts == 2          # a new night may restart it again


def test_never_restarts_thesky_under_a_closed_roof(tmp_path):
    w, mem = World([False], safe=False), {}
    rec = w.before(_cfg(tmp_path), mem)
    assert rec["state"] == "held" and w.restarts == 0 and "UNSAFE" in rec["detail"]
    w.safe_ans = True               # the one restart is still there once it opens
    w.before(_cfg(tmp_path), mem, NOW + timedelta(minutes=5))
    assert w.restarts == 1


def test_a_failed_restart_does_not_connect_again(tmp_path):
    w = World([False], restart=(False, "TheSky64 could not be closed"))
    rec = w.before(_cfg(tmp_path), {})
    assert rec["state"] == "held" and w.connects == 1 and "could not be closed" in rec["detail"]


def test_an_unreadable_nina_or_an_error_never_holds(tmp_path):
    w = World([None])
    assert w.before(_cfg(tmp_path), {})["state"] == "unknown" and w.restarts == 0

    async def boom(*_a):
        raise RuntimeError("x")
    w.connect = boom
    assert w.before(_cfg(tmp_path), {})["state"] == "unknown"


def test_modes(tmp_path):
    w = World([False])
    assert w.before(_cfg(tmp_path, mount_link_mode="off"), {})["state"] == "off"
    assert w.connects == 0
    rec = w.before(_cfg(tmp_path, mount_link_mode="alert"), {})
    assert rec["state"] == "alert" and "starts anyway" in rec["detail"]
    assert ml.mode(_cfg(tmp_path)) == "stop" == ml.mode(_cfg(tmp_path, mount_link_mode="?"))


@pytest.mark.parametrize("answer, want", [
    ((True, {}, ""), (True, "")), ((False, {}, ERR), (False, ERR)),
    ((False, {}, "skipped (mount parked by day)"), (None, "skipped (mount parked by day)"))])
def test_connect_reads_the_preflight_helper(tmp_path, monkeypatch, answer, want):
    from photonscript.scheduler import preflight

    async def fake(_cfg, device, attempts, armer):
        assert device == "mount" and armer == "me"
        return answer
    monkeypatch.setattr(preflight, "_ensure_connected", fake)

    async def read(_cfg):
        return answer[0]
    monkeypatch.setattr(ml, "read_connected", read)
    assert asyncio.run(ml.connect(_cfg(tmp_path), "me")) == want


def test_connect_with_nina_down_is_no_verdict(tmp_path, monkeypatch):
    from photonscript.scheduler import preflight

    async def down(*_a, **_k):
        raise ConnectionError("refused")
    monkeypatch.setattr(preflight, "_ensure_connected", down)
    assert asyncio.run(ml.connect(_cfg(tmp_path), None))[0] is None


@pytest.mark.parametrize("reads, want", [
    ([False] * 3 + [True], (True, "")),              # slow, but it lands
    ([None] * 3 + [True], (True, "")),
    ([False] * 10 + [True], (True, "")),             # on the last look
    ([False] * 11, (False, "ReadTimeout: ")),
    ([None] * 11, (None, "ReadTimeout: "))])
def test_a_slow_connect_gets_time_to_land(tmp_path, monkeypatch, reads, want):
    from photonscript.scheduler import preflight
    left = list(reads)

    async def slow(*_a, **_k):
        return False, {}, "ReadTimeout: "

    async def read(_cfg):
        return left.pop(0)
    monkeypatch.setattr(preflight, "_ensure_connected", slow)
    monkeypatch.setattr(ml, "read_connected", read)
    assert asyncio.run(ml.connect(_cfg(tmp_path), None)) == want


def test_a_dead_nina_never_restarts_thesky_or_holds(tmp_path, monkeypatch):
    """The real connect helper on a closed port: it answers (False, {}, err)
    instead of raising, which read as "no mount" at first."""
    from photonscript.scheduler import preflight

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(preflight, "asyncio", type("A", (), {"sleep": staticmethod(no_sleep)}))
    monkeypatch.setattr(ml, "CONNECT_WAIT_S", 3.0)      # a refused read takes 2 s
    cfg = _cfg(tmp_path, nina_base_url="http://127.0.0.1:9/v2/api")
    w = World([False])
    rec = asyncio.run(ml.before_dispatch(
        cfg, _Armer(flight=True), {}, night="2026-12-18", now=NOW, connect_fn=None,
        restart_fn=w.restart, safe_fn=w.safe, notify=w.notify))
    assert rec["state"] == "unknown" and w.restarts == 0 and w.pages == []


def test_find_exe_is_the_64_bit_one(tmp_path):
    root = tmp_path / "Software Bisque" / "TheSkyX Professional Edition"
    (root / "TheSky64").mkdir(parents=True)
    (root / "TheSkyX.exe").write_text("")
    beta = root / "branches" / "aadd" / "beta"      # as on the scope PC
    beta.mkdir(parents=True)
    (beta / "TheSky64.exe").write_text("")
    assert ml.find_exe(roots=[str(tmp_path / "Software Bisque")]) is None
    (root / "TheSky64" / "TheSky64.exe").write_text("")
    assert ml.find_exe(roots=[str(tmp_path / "Software Bisque")])\
        == str(root / "TheSky64" / "TheSky64.exe")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_launch_returns_while_the_app_runs(tmp_path):
    folder = tmp_path / "Program Files (x86)" / "Software Bisque"
    folder.mkdir(parents=True)
    exe, mark = folder / "fake sky.cmd", folder / "started.txt"
    exe.write_text('@echo off\necho up > "%~dp0started.txt"\nping -n 6 127.0.0.1 >nul\nexit\n')
    t0 = time.monotonic()
    ml.launch(str(exe))
    assert time.monotonic() - t0 < 4
    while not mark.exists() and time.monotonic() - t0 < 5:
        time.sleep(0.1)
    assert mark.exists()


# ------------------------------------------------------------------ the armer

@pytest.fixture
def armer(tmp_path, monkeypatch):
    a = armer_mod.Armer(_cfg(tmp_path))
    now = datetime.utcnow()
    a.plan = {"night_of": "2026-12-18",
              "preconfig_utc": (now - timedelta(minutes=1)).isoformat() + "Z",
              "dawn_utc": (now + timedelta(hours=11)).isoformat() + "Z"}
    a.notes, a.calls, a.built = [], [], []

    async def fake_notify(_c, message, title="", priority=0, **_k):
        a.notes.append((title, priority, message))

    async def fake_nina(key, **_k):
        a.calls.append(key)
        return {"Response": "ok"}

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(armer_mod, "notify", fake_notify)
    for name in ("_story", "_focuser_guard_preconfig", "_apps_alert",
                 "_focuser_shared_check"):
        monkeypatch.setattr(a, name, nothing)
    monkeypatch.setattr(a, "_nina", fake_nina)
    monkeypatch.setattr(a, "_dispatch", lambda: a.built.append(1) or False)
    return a


def _before(monkeypatch, *states):
    left = list(states)

    async def fake(_cfg, _armer, _mem, *, night):
        assert night == "2026-12-18"
        return {"state": left.pop(0) if len(left) > 1 else left[0], "detail": "no mount"}
    monkeypatch.setattr(ml, "before_dispatch", fake)


def test_no_mount_at_preconfig_waits_armed_and_tries_again(armer, monkeypatch):
    _before(monkeypatch, "held", "ok")
    armer.state = "ARMED"
    asyncio.run(armer._tick())
    assert armer.state == "ARMED" and "Waiting for the mount" in armer.detail
    assert armer.calls == [] and armer.built == [] and armer.notes == []
    asyncio.run(armer._tick())                       # not before RETRY_MIN
    assert armer.built == []
    armer._mount_hold_until = datetime.utcnow() - timedelta(seconds=1)
    asyncio.run(armer._tick())
    assert armer.built == [1] and armer._mount_hold_until is None


def test_no_mount_until_dawn_ends_the_wait(armer, monkeypatch):
    _before(monkeypatch, "held")
    armer.state = "ARMED"
    asyncio.run(armer._tick())
    armer.plan["dawn_utc"] = (datetime.utcnow() - timedelta(minutes=1)).isoformat() + "Z"
    asyncio.run(armer._tick())
    assert armer.state == "ERROR" and "never connected" in armer.detail


@pytest.mark.parametrize("state", ["ok", "recovered", "unknown", "alert", "off"])
def test_anything_but_held_goes_on(armer, monkeypatch, state):
    _before(monkeypatch, state)
    asyncio.run(armer._dispatch_and_start())
    assert armer.built == [1]


def test_a_resume_with_no_mount_keeps_the_callers_state(armer, monkeypatch):
    _before(monkeypatch, "held")
    armer.state = "PAUSED_OPERATOR"
    assert asyncio.run(armer._dispatch_and_start(companion=False, fail_state=None)) is False
    assert armer.state == "PAUSED_OPERATOR" and armer.detail == "no mount"
    assert armer.calls == []


# ------------------------------------------------------------------ during the night

class _Armer:
    state = "RUNNING"

    def __init__(self, ok=True, warming=None, flight=False):
        self.ok, self.warming, self.flight, self.pauses = ok, warming, flight, []

    def dispatch_in_flight(self):
        return self.flight

    async def _sequence_warming(self, _url):
        return self.warming

    async def pause(self, **kw):
        self.pauses.append(kw)
        return {"ok": self.ok, "detail": "armer said no"}


def _night(cfg, a, reads, busy=("Take Exposure",), reconnect=False):
    """One watch() per 30 s tick; reads: the mount flag per tick."""
    mem, pages, out = {}, [], []

    async def read(_c):
        return reads[len(out)]

    async def run(_c):
        return list(busy) if busy is not None else None

    async def conn(_c, _a):
        return reconnect, "" if reconnect else ERR

    async def notify(_c, msg, **kw):
        pages.append((kw["priority"], msg))
    for i in range(len(reads)):
        out.append(asyncio.run(ml.watch(
            cfg, a, mem, now=NOW + timedelta(seconds=30 * i), read_fn=read, busy_fn=run,
            connect_fn=conn, notify=notify))["state"])
        if out[-1] == "stop":
            break
    return out, pages


def test_a_lost_mount_stops_both_rigs_after_three_minutes(tmp_path):
    a = _Armer()
    out, pages = _night(_cfg(tmp_path), a, [False] * 20)
    assert out == ["lost"] * 6 + ["stop"]
    assert a.pauses[0]["piggy"] == "pause" and a.pauses[0]["when"] == "now"
    assert len(a.pauses) == 1 and pages[0][0] == 1 and "press Resume" in pages[0][1]


def test_a_short_dropout_or_a_reconnect_stops_nothing(tmp_path):
    a = _Armer()
    out, pages = _night(_cfg(tmp_path), a, [False, False, True, False, False, True])
    assert out == ["lost", "lost", "ok"] * 2 and not pages
    out, pages = _night(_cfg(tmp_path), a, [False, False, False, True], reconnect=True)
    assert out == ["lost", "lost", "reconnected", "ok"] and not pages and not a.pauses


@pytest.mark.parametrize("kw, busy, reads", [
    ({}, ("Take Exposure",), [None] * 12),            # NINA not readable
    ({}, [], [False] * 12),                           # sequence idle / over
    ({}, None, [False] * 12),                         # sequence not readable
    ({"warming": "Warm Camera"}, ("Warm Camera",), [False] * 12),   # End area
    ({"flight": True}, ("Take Exposure",), [False] * 12)])
def test_only_a_clear_loss_while_imaging_counts(tmp_path, kw, busy, reads):
    a = _Armer(**kw)
    out, pages = _night(_cfg(tmp_path), a, reads, busy=busy)
    assert set(out) <= {"unknown", "skip"} and not pages and not a.pauses


def test_alert_mode_and_a_failed_stop_page_once(tmp_path):
    a = _Armer()
    out, pages = _night(_cfg(tmp_path, mount_link_mode="alert"), a, [False] * 20)
    assert "alert" in out and len(pages) == 1 and "Nothing was stopped" in pages[0][1]
    assert not a.pauses
    a = _Armer(ok=False)
    out, pages = _night(_cfg(tmp_path), a, [False] * 20)
    assert "stop_failed" in out and len(pages) == 1 == len(a.pauses)
    assert "Make Safe" in pages[0][1]


def test_the_running_tick_watches_the_mount(armer, monkeypatch):
    seen = []

    async def yes(*_a, **_k):
        return True

    async def fake_watch(_cfg, a, _mem, *, now):
        seen.append(now)
        a.state = "PAUSED_OPERATOR"

    async def nothing(*_a, **_k):
        return None
    armer.state = "RUNNING"
    monkeypatch.setattr(ml, "watch", fake_watch)
    monkeypatch.setattr(armer, "_is_safe", yes)
    monkeypatch.setattr(armer, "_effective_safe", yes)
    for name in ("_watch_safety_monitor", "_maybe_warn_not_guiding", "_unguided_guard",
                 "_reconcile_cooler"):
        monkeypatch.setattr(armer, name, nothing)
    asyncio.run(armer._tick())
    assert len(seen) == 1


def test_the_setting_is_on_the_settings_page_and_files_are_ascii():
    from photonscript.scheduler import app
    assert '("mount_link_mode", "PS_MOUNT_LINK_MODE"' in Path(app.__file__).read_text(encoding="utf-8")
    Path(ml.__file__).read_text(encoding="utf-8").encode("ascii")
