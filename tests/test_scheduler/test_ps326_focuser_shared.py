"""PS-326: both NINAs on the same focuser.

The readings are the ones of 2026-12-28 on the scope PC: at 20:01 MST NINA #2
(ZWO's ASCOM driver, picked by USB order) was driving the RC16's focuser, and
after the switch to the native driver, picked by name, both read their own.
"""
import asyncio

import pytest

from photonscript.scheduler import armer as armer_mod
from photonscript.scheduler import focuser_shared as fsh
from photonscript.scheduler import preflight
from photonscript.shared.config import PhotonScriptConfig


def _info(name, pos, temp, connected=True, moving=False):
    return {"Name": name, "Position": pos, "Temperature": temp,
            "Connected": connected, "IsMoving": moving}


RC16 = _info("EAF(MainRC16)", 5048, 10.289999961853027)
PIGGY = _info("EAF(PigAstro)", 10958, 9.289999961853027)
SWAP1 = _info("EAF(MainRC16)", 10858, 10.289999961853027)
SWAP2 = _info("ZWO Focuser", 10858, 10.289999961853027)
GONE = _info("", 0, "NaN", connected=False)


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.delenv("PS_FOCUSER_SHARED_CHECK", raising=False)


def _cfg(tmp_path, **kw):
    kw.setdefault("piggyback_enabled", True)
    return PhotonScriptConfig(_env_file=None, data_dir=tmp_path / "data", **kw)


def _check(cfg, pairs, connect=False):
    """pairs: successive (NINA #1, NINA #2) payloads; the last one repeats."""
    seen = {"rc16": 0, "piggyback": 0}
    log = {"connects": [], "reads": seen, "slept": 0}

    async def get(_c, rig):
        i = min(seen[rig], len(pairs) - 1)
        seen[rig] += 1
        return fsh.reading(pairs[i][rig == "piggyback"])

    async def connector(_c, rig):
        log["connects"].append(rig)

    async def sleep(_s):
        log["slept"] += 1
    rec = asyncio.run(fsh.check(cfg, connect=connect, get=get,
                                connector=connector, sleep=sleep))
    return rec, log


# ------------------------------------------------------------------ verdict

def test_the_2026_12_28_swap_is_shared_and_blocks(tmp_path):
    rec, log = _check(_cfg(tmp_path), [(SWAP1, SWAP2)])
    assert (rec["verdict"], rec["level"], rec["enforced"]) == ("shared", "block", True)
    assert "10858" in rec["line"] and "by its own name" in rec["fix"]
    assert log["reads"] == {"rc16": 2, "piggyback": 2}   # never on one read


def test_after_the_fix_they_are_separate(tmp_path):
    rec, log = _check(_cfg(tmp_path), [(RC16, PIGGY)])
    assert (rec["verdict"], rec["level"], rec["enforced"]) == ("separate", "ok", False)
    assert rec["fix"] is None and log["slept"] == 0


@pytest.mark.parametrize("a, b, want", [
    (RC16, _info("EAF(mainrc16)", 7000, 3.0), "shared"),         # same unit name
    (_info("EAF(A)", 5000, 9.0), _info("EAF(B)", 5000, 9.0), "separate"),
    (RC16, _info("ZWO Focuser (1)", 10958, 9.3), "separate"),    # by position
    (RC16, _info("ZWO Focuser", 5048, 11.29), "shared"),         # temp a step apart
    (RC16, _info("ZWO Focuser", 5048, 21.29), "separate"),
    (_info("ZWO Focuser", 5048, None), _info("ZWO Focuser", 5048, None), "shared"),
    (_info("ZWO Focuser", 0, 9.0), _info("ZWO Focuser", 0, 9.0), "unknown"),
    (RC16, GONE, "unknown"),
    (RC16, None, "unknown"),
    (RC16, _info("ZWO Focuser", 5048, 10.3, moving=True), "unknown"),
])
def test_judge(a, b, want):
    assert fsh.judge(fsh.reading(a), fsh.reading(b))[0] == want


def test_one_matching_read_is_not_enough(tmp_path):
    crossing = _info("ZWO Focuser", 5048, 10.29)
    rec, _ = _check(_cfg(tmp_path), [(RC16, crossing),
                                     (RC16, _info("ZWO Focuser", 5100, 10.29))])
    assert rec["verdict"] == "separate"


def test_a_finished_move_is_judged_on_two_still_reads(tmp_path):
    moving = _info("ZWO Focuser", 10858, 10.29, moving=True)
    rec, log = _check(_cfg(tmp_path), [(SWAP1, moving), (SWAP1, SWAP2)])
    assert rec["verdict"] == "shared" and log["reads"]["rc16"] == 3


def test_unreadable_never_blocks(tmp_path):
    rec, _ = _check(_cfg(tmp_path), [(RC16, GONE)])
    assert (rec["verdict"], rec["enforced"]) == ("unknown", False)
    assert "NINA #2" in rec["line"] and fsh.push_text(rec) is None


def test_a_disconnected_focuser_is_connected_first(tmp_path):
    rec, log = _check(_cfg(tmp_path), [(SWAP1, GONE), (SWAP1, SWAP2)], connect=True)
    assert log["connects"] == ["piggyback"] and rec["verdict"] == "shared"


def test_a_reader_that_raises_is_unknown(tmp_path):
    async def boom(_c, _r):
        raise RuntimeError("x")
    rec = asyncio.run(fsh.check(_cfg(tmp_path), get=boom))
    assert rec["verdict"] == "unknown" and not rec["enforced"]


def test_off_and_single_rig_do_not_read(tmp_path):
    assert _check(_cfg(tmp_path, focuser_shared_check="off"), [(SWAP1, SWAP2)])[0] is None
    assert _check(_cfg(tmp_path, piggyback_enabled=False), [(SWAP1, SWAP2)])[0] is None


def test_warn_mode_pages_but_does_not_enforce(tmp_path):
    rec, _ = _check(_cfg(tmp_path, focuser_shared_check="warn"), [(SWAP1, SWAP2)])
    assert (rec["level"], rec["enforced"]) == ("warn", False)
    assert "starts anyway" in fsh.push_text(rec)


def test_default_is_block_and_a_typo_stays_block(tmp_path):
    assert fsh.mode(_cfg(tmp_path)) == "block"
    assert fsh.mode(_cfg(tmp_path, focuser_shared_check="blok")) == "block"


# --------------------------------------------- preflight, arm, dispatch, companion

def _fake_reads(monkeypatch, a, b):
    async def get(_c, rig):
        return fsh.reading(b if rig == "piggyback" else a)

    async def connector(_c, _r):
        return None
    monkeypatch.setattr(fsh, "_get", get)
    monkeypatch.setattr(fsh, "_connect", connector)
    monkeypatch.setattr(fsh, "READ_GAP_S", 0.0)


@pytest.mark.parametrize("b, mode, status", [
    (SWAP2, "block", "fail"), (SWAP2, "warn", "warn"),
    (PIGGY, "block", "pass"), (GONE, "block", "warn")])
def test_preflight_row(tmp_path, monkeypatch, b, mode, status):
    _fake_reads(monkeypatch, SWAP1, b)
    row = asyncio.run(preflight._focuser_check(_cfg(tmp_path, focuser_shared_check=mode)))
    assert (row["name"], row["status"]) == ("Separate focusers", status)
    assert ("Fix:" in row["detail"]) == (b is SWAP2)


def test_run_preflight_is_a_no_go_on_a_shared_focuser(tmp_path, monkeypatch):
    _fake_reads(monkeypatch, SWAP1, SWAP2)

    async def connected(*_a, **_k):
        return True, {}, ""
    monkeypatch.setattr(preflight, "_ensure_connected", connected)
    out = asyncio.run(preflight.run_preflight(
        _cfg(tmp_path, image_watch_dir=str(tmp_path)), test_push=False))
    row = [c for c in out["checks"] if c["name"] == "Separate focusers"]
    assert len(row) == 1 and row[0]["status"] == "fail" and out["go"] is False


@pytest.fixture
def armer(tmp_path, monkeypatch):
    a = armer_mod.Armer(_cfg(tmp_path))
    a.sequence_path = tmp_path / "sequences" / "tonight.json"
    a.plan = {"night_of": "2026-12-28"}
    a.notes, a.calls = [], []

    async def fake_notify(_c, message, title="", priority=0, **_k):
        a.notes.append((title, priority, message))
        return True

    async def fake_nina(key, **_k):
        a.calls.append(key)
        return {"Response": "ok"}
    monkeypatch.setattr(armer_mod, "notify", fake_notify)
    a._nina = fake_nina
    return a


def test_dispatch_loads_nothing_on_a_shared_focuser(armer, monkeypatch):
    _fake_reads(monkeypatch, SWAP1, SWAP2)
    monkeypatch.setattr(armer, "_dispatch", lambda: pytest.fail("built the night"))
    assert asyncio.run(armer._dispatch_and_start()) is False
    assert armer.state == "ERROR"
    assert "Focuser check blocked the night" in armer.detail
    assert not {"sequence_stop", "sequence_load", "sequence_start"} & set(armer.calls)
    assert [n for n in armer.notes if n[1] == 1 and "Dispatch FAILED" in n[2]]
    assert armer.status()["focuser_shared"]["enforced"] is True


def test_redispatch_keeps_the_callers_state(armer, monkeypatch):
    _fake_reads(monkeypatch, SWAP1, SWAP2)
    before = armer.state
    assert asyncio.run(armer._dispatch_and_start(companion=False, fail_state=None)) is False
    assert armer.state == before


@pytest.mark.parametrize("a, b, mode", [
    (RC16, PIGGY, "block"), (RC16, GONE, "block"), (SWAP1, SWAP2, "warn")])
def test_dispatch_goes_on_otherwise(armer, monkeypatch, a, b, mode):
    _fake_reads(monkeypatch, a, b)
    armer.config.focuser_shared_check = mode
    reached = []
    monkeypatch.setattr(armer, "_dispatch", lambda: reached.append(1) or False)
    asyncio.run(armer._dispatch_and_start())
    assert reached == [1]


def test_companion_is_not_started_on_a_shared_focuser(armer, monkeypatch):
    from photonscript.shared import rigs
    _fake_reads(monkeypatch, SWAP1, SWAP2)

    async def never(*_a, **_k):
        pytest.fail("dispatched")
    monkeypatch.setattr(rigs, "nina_dispatch", never)
    rec = asyncio.run(armer._dispatch_piggyback_companion("pilot"))
    assert rec["state"] == "failed" and "SAME focuser" in rec["detail"]
    assert any("NOT started" in n[2] for n in armer.notes)


def test_arm_pages_once_with_the_fix_and_logs_an_event(armer, monkeypatch, tmp_path):
    _fake_reads(monkeypatch, SWAP1, SWAP2)
    asyncio.run(armer._focuser_shared_at_arm())
    assert [(t, p) for t, p, _ in armer.notes] == [(fsh.PUSH_TITLE, 1)]
    assert "will not start until" in armer.notes[0][2]
    from photonscript.shared.night_events import events_path
    text = events_path(armer.config, "2026-12-28").read_text(encoding="utf-8")
    assert '"focuser_shared"' in text and '"shared"' in text


def test_arm_is_quiet_when_separate(armer, monkeypatch):
    _fake_reads(monkeypatch, RC16, PIGGY)
    asyncio.run(armer._focuser_shared_at_arm())
    assert armer.notes == [] and armer.status()["focuser_shared"]["level"] == "ok"


def test_the_setting_is_on_the_settings_page():
    from photonscript.scheduler import app
    from pathlib import Path
    src = Path(app.__file__).read_text(encoding="utf-8")
    assert '("focuser_shared_check", "PS_FOCUSER_SHARED_CHECK"' in src
