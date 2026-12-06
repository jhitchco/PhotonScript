"""PS-300: a failing plate solve must not eat the open-roof window.

NINA's Center retries its whole plate-solve loop Attempts times, and each
pass runs PlateSolveSettings.NumberOfAttempts solves (exposure, ASTAP, blind
failover, ReattemptDelay). With Attempts=2 and 5 solves 30 s apart a failing
Center took 21 of 40 open minutes on 2026-12-04 and about 80 of 230 safe
minutes on 2026-12-05. Every Center now runs once (a failure continues to
imaging on the TPoint + ProTrack pointing) and the settings ledger warns
when NINA #1 retries more than 3 times or waits more than 0.25 min.
"""
from photonscript.scheduler import nina_sequence_json as nsj
from photonscript.scheduler.sequence_lint import _exec_items
from tests.test_scheduler.test_ps92_sequence import _seq
from tests.test_scheduler.test_settings_ledger import _cfg, _nina_collector, _row, _take, pushes  # noqa: F401

CENTER = "NINA.Sequencer.SequenceItem.Platesolving.Center, NINA.Sequencer"


def _centers(seq):
    return [it for it in _exec_items(seq) if it.get("$type") == CENTER]


def test_every_center_runs_once_and_continues_on_error():
    for guided in (True, False):
        cs = _centers(_seq(guided=guided))
        assert cs, "the sequence has Centers"
        assert all(c["Attempts"] == 1 for c in cs)
        assert all(c["ErrorBehavior"] == 0 for c in cs)


def test_center_builder_uses_the_constant():
    class T:
        ra_hours, dec_degrees, name = 1.0, 30.0, "x"
    assert nsj.CENTER_ATTEMPTS == 1
    assert nsj._center(T)["Attempts"] == nsj.CENTER_ATTEMPTS


def _ps(attempts, delay):
    def fn(fx):
        fx["profile"]["PlateSolveSettings"]["NumberOfAttempts"] = attempts
        fx["profile"]["PlateSolveSettings"]["ReattemptDelay"] = delay
    return fn


def test_ledger_warns_on_slow_plate_solve_retries(tmp_path, pushes):  # noqa: F811
    r = _take(_cfg(tmp_path), nina1=_nina_collector("nina1", _ps(5, 0.5)))
    assert _row(r, "nina1_platesolve_attempts")["status"] == "warn"
    assert _row(r, "nina1_platesolve_reattempt_delay")["status"] == "warn"


def test_ledger_passes_fast_plate_solve_retries(tmp_path, pushes):  # noqa: F811
    r = _take(_cfg(tmp_path), nina1=_nina_collector("nina1", _ps(3, 0.25)))
    assert _row(r, "nina1_platesolve_attempts")["status"] == "pass"
    assert _row(r, "nina1_platesolve_reattempt_delay")["status"] == "pass"
