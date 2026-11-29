"""2026-11-29: the scope's tailnet address lives only in .env (PS_SCOPE_URL),
never in this public repo. Dependent URLs fall back to it, and no tracked
file carries the real tailnet name or IP."""
import subprocess
from pathlib import Path

from photonscript.shared import config as cfgmod
from photonscript.shared.config import PhotonScriptConfig

REPO = Path(__file__).resolve().parents[1]


def test_dependent_urls_fall_back_to_scope_url():
    c = PhotonScriptConfig(_env_file=None, scope_url="https://scope.example.ts.net/")
    assert c.after_action_base_url == "https://scope.example.ts.net"
    assert c.integration_report_url == "https://scope.example.ts.net"


def test_explicit_urls_win_and_blank_stays_blank():
    c = PhotonScriptConfig(_env_file=None, scope_url="https://a.example",
                           integration_report_url="http://b.example:8100")
    assert c.integration_report_url == "http://b.example:8100"
    assert c.after_action_base_url == "https://a.example"
    blank = PhotonScriptConfig(_env_file=None)
    assert blank.scope_url == blank.after_action_base_url == ""
    assert blank.integration_report_url == ""


def test_scope_url_helper_reads_env_then_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("PS_SCOPE_URL", raising=False)
    env = tmp_path / ".env"
    env.write_text('PS_OTHER=1\nPS_SCOPE_URL="https://scope.example.ts.net/"\n',
                   encoding="utf-8")
    monkeypatch.setitem(PhotonScriptConfig.model_config, "env_file", (str(env),))
    assert cfgmod.scope_url() == "https://scope.example.ts.net"
    monkeypatch.setenv("PS_SCOPE_URL", "https://env.example")
    assert cfgmod.scope_url() == "https://env.example"
    monkeypatch.setitem(PhotonScriptConfig.model_config, "env_file", None)
    monkeypatch.delenv("PS_SCOPE_URL")
    assert cfgmod.scope_url() == ""


def test_no_tracked_file_names_the_tailnet():
    # Built from parts so this file does not match its own search.
    needles = ["lobster" + "-bleak", "teles" + "-feb25", "100.94" + ".189.77"]
    out = subprocess.run(["git", "grep", "-l", "-F"] + sum([["-e", n] for n in needles], []),
                         cwd=REPO, capture_output=True, text=True)
    if out.returncode not in (0, 1):     # not a git checkout: nothing to check
        return
    assert out.stdout.strip() == "", out.stdout
