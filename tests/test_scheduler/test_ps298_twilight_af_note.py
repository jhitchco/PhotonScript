"""PS-298: the twilight autofocus note never claims the AF worked.

NINA's RunAutofocus continues on error and the sequencer cannot branch on
its result, so the note after it runs either way. 2026-12-04 printed
"[Startup] twilight autofocus complete (filter L)" after both twilight AF
runs failed on clouds."""
import json

from photonscript.scheduler.sequence_lint import _exec_items
from tests.test_scheduler.test_ps92_sequence import _seq


def _texts(seq):
    out = []
    for it in _exec_items(seq):
        for k in ("Text", "Message"):
            if isinstance(it.get(k), str):
                out.append(it[k])
    return out


def test_twilight_af_note_says_attempt_not_complete():
    seq = _seq(guided=False)
    texts = _texts(seq)
    raw = json.dumps(seq)
    assert "autofocus complete" not in raw
    note = [t for t in texts if "twilight autofocus attempt ended" in t]
    assert len(note) == 1
    assert "NINA's log has the result" in note[0]
    # it still follows the twilight AF
    items = list(_exec_items(seq))
    i_af = next(i for i, it in enumerate(items) if "RunAutofocus" in it.get("$type", ""))
    i_note = next(i for i, it in enumerate(items)
                  if "twilight autofocus attempt ended" in str(it.get("Text") or it.get("Message")))
    assert i_af < i_note
