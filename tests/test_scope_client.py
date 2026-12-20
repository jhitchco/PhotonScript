"""PS-315: the desktop scope client and `photonscript scope ...`.

No network: every request goes to an httpx.MockTransport fake of the
scope's API. Addresses are placeholders (the repo is public).
"""

from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from photonscript import scope_client as sc
from photonscript import scope_cli

SERVE = "https://scope.example.test"
DIRECT = "http://scope.example.test:8100"
TOKEN = "t0ken-for-tests"

HEALTH = {"ok": True, "version": "abc1234 (Dec 12 13:32)", "commit": "a" * 40,
          "uptime_s": 90061, "started_at": "2026-12-18T23:10:30+00:00",
          "armer": "IDLE", "update": {"status": "good", "reason": ""}}
ARM = {"state": "IDLE", "night_of": "2026-12-19", "guiding": "unguided",
       "detail": "", "pause": None}
CONFIG = [{"group": "Guiding", "fields": [
    {"env": "PS_UNGUIDED_MAX_EXPOSURE_S", "label": "Unguided max exposure",
     "type": "float", "secret": False, "restart": False, "value": "900.0"},
    {"env": "PS_PUSHOVER_TOKEN", "label": "Pushover token", "type": "str",
     "secret": True, "restart": False, "value": "ab***"}]}]


class Fake:
    """A fake scope API; records every request."""

    def __init__(self, down=(), status=None):
        self.down = set(down)        # base URLs that refuse to connect
        self.status = status or {}   # path -> status code override
        self.calls: list[httpx.Request] = []
        self.posted: dict = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        base = f"{req.url.scheme}://{req.url.host}" + (
            f":{req.url.port}" if req.url.port not in (None, 443, 80) else "")
        if base in self.down:
            raise httpx.ConnectError("down", request=req)
        path = req.url.path
        if path in self.status:
            return httpx.Response(self.status[path], json={"detail": "nope"})
        if path == "/api/health":
            return httpx.Response(200, json=HEALTH)
        if path == "/api/arm" and req.method == "GET":
            return httpx.Response(200, json=ARM)
        if path == "/api/config" and req.method == "GET":
            return httpx.Response(200, json=CONFIG)
        if req.method == "POST":
            self.posted[path] = json.loads(req.content or b"{}")
            return httpx.Response(200, json={"ok": True, "path": path})
        if path == "/api/logs/tail":
            return httpx.Response(200, json={"offset": 9, "lines": [
                "a cooler line\n", "a guider line\n"]})
        if path.startswith("/api/report/") and path.endswith("/email-bundle"):
            return httpx.Response(200, json={"subject": "s", "sent": True})
        return httpx.Response(200, json={"path": path, "q": dict(req.url.params)})


def _client(fake, urls=(SERVE, DIRECT), token=TOKEN):
    return sc.ScopeClient(list(urls), token,
                          client=httpx.Client(transport=httpx.MockTransport(fake)))


@pytest.fixture
def cli(monkeypatch):
    """Run `photonscript scope ...` against a Fake; returns (invoke, fake)."""
    fake = Fake()
    monkeypatch.setattr(scope_cli, "_client", lambda url: _client(fake))
    monkeypatch.setattr(sc, "local_main_sha", lambda repo=None: "b" * 40)
    from photonscript.cli import app

    def invoke(*args):
        return CliRunner().invoke(app, ["scope", *args])
    return invoke, fake


# ---------------------------------------------------------------- client
def test_falls_back_to_the_direct_address_when_serve_is_down():
    fake = Fake(down={SERVE})
    with _client(fake) as c:
        assert c.resolve() == DIRECT
        assert c.health["commit"] == "a" * 40
        assert c.get_json("/api/arm")["state"] == "IDLE"
    assert str(fake.calls[-1].url).startswith(DIRECT)


def test_unreachable_names_every_address_tried():
    with _client(Fake(down={SERVE, DIRECT})) as c:
        with pytest.raises(sc.ScopeUnreachable) as e:
            c.resolve()
    assert SERVE in str(e.value) and DIRECT in str(e.value)


def test_no_url_is_a_clear_error():
    with _client(Fake(), urls=()) as c:
        with pytest.raises(sc.ScopeUnreachable, match="PS_SCOPE_URL"):
            c.resolve()


def test_token_rides_only_in_the_header():
    fake = Fake()
    with _client(fake) as c:
        c.get_json("/api/arm", {"x": "1"})
    req = fake.calls[-1]
    assert req.headers[sc.TOKEN_HEADER] == TOKEN
    assert TOKEN not in str(req.url)


def test_no_token_sends_no_header():
    fake = Fake()
    with _client(fake, token="") as c:
        c.get_json("/api/arm")
    assert sc.TOKEN_HEADER not in fake.calls[-1].headers


def test_http_error_raises_with_the_detail():
    with _client(Fake(status={"/api/nightplan": 500})) as c:
        with pytest.raises(sc.ScopeError) as e:
            c.get_json("/api/nightplan")
    assert e.value.status == 500 and "nope" in str(e.value)


def test_only_api_paths():
    with _client(Fake()) as c:
        with pytest.raises(ValueError):
            c.request("GET", "/etc/passwd")


@pytest.mark.parametrize("raw,want", [
    ("/api/arm", "/api/arm"),
    ("api/arm", "/api/arm"),
    ("C:/Program Files/Git/api/arm", "/api/arm"),   # Git Bash path rewrite
])
def test_normalize_path(raw, want):
    assert sc.normalize_path(raw) == want


def test_env_value_reads_env_files_later_file_wins(tmp_path, monkeypatch):
    a = tmp_path / "a.env"
    b = tmp_path / "b.env"
    a.write_text("PS_SCOPE_URL=https://one.example.test\nPS_DEPLOY_URL=http://d:8100\n")
    b.write_text('PS_SCOPE_URL="https://two.example.test"  # comment\n')
    for k in ("PS_SCOPE_URL", "PS_DEPLOY_URL", "PS_REMOTE_CLI_URL"):
        monkeypatch.delenv(k, raising=False)
    assert sc.env_value("PS_SCOPE_URL", [str(a), str(b)]) == "https://two.example.test"
    assert sc.default_urls([str(a), str(b)]) == ["https://two.example.test", "http://d:8100"]
    monkeypatch.setenv("PS_SCOPE_URL", "https://env.example.test/")
    assert sc.default_urls([str(a)])[0] == "https://env.example.test"


def test_admin_token_wins_over_remote_cli_token(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("PS_REMOTE_CLI_TOKEN=cli\n")
    monkeypatch.delenv("PS_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("PS_REMOTE_CLI_TOKEN", raising=False)
    assert sc.default_token([str(f)]) == "cli"
    monkeypatch.setenv("PS_ADMIN_TOKEN", "admin")
    assert sc.default_token([str(f)]) == "admin"


def test_parse_assignments_adds_the_prefix():
    assert sc.parse_assignments(["unguided_max_exposure_s=60", "PS_X = 1"]) == {
        "PS_UNGUIDED_MAX_EXPOSURE_S": "60", "PS_X": "1"}
    with pytest.raises(ValueError):
        sc.parse_assignments(["nope"])


# ---------------------------------------------------------------- CLI
def test_status_flags_an_undeployed_merge(cli):
    invoke, _ = cli
    r = invoke("status", "--json")
    assert r.exit_code == 0, r.output
    s = json.loads(r.output)
    assert s["behind_main"] is True and s["armer"] == "IDLE"
    assert s["origin_main"] == "b" * 40


def test_status_summary_up_to_date():
    s = scope_cli.status_summary(HEALTH, ARM, "a" * 40)
    assert s["behind_main"] is False


def test_config_get_reads_live_values(cli):
    invoke, _ = cli
    r = invoke("config", "get", "unguided_max_exposure_s", "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["settings"] == {"PS_UNGUIDED_MAX_EXPOSURE_S": "900.0"}


def test_config_get_unknown_key_exits_1(cli):
    invoke, _ = cli
    r = invoke("config", "get", "PS_NOT_A_SETTING")
    assert r.exit_code == 1


def test_config_set_without_yes_shows_the_diff_and_writes_nothing(cli):
    invoke, fake = cli
    r = invoke("config", "set", "PS_UNGUIDED_MAX_EXPOSURE_S=60")
    assert r.exit_code == 2
    assert "900.0 -> 60" in r.output
    assert fake.posted == {}


def test_config_set_with_yes_posts(cli):
    invoke, fake = cli
    r = invoke("config", "set", "PS_UNGUIDED_MAX_EXPOSURE_S=60", "--yes")
    assert r.exit_code == 0, r.output
    assert fake.posted["/api/config"] == {"PS_UNGUIDED_MAX_EXPOSURE_S": "60"}


def test_config_set_refuses_unknown_settings(cli):
    invoke, fake = cli
    r = invoke("config", "set", "PS_TYPO=1", "--yes")
    assert r.exit_code == 1 and fake.posted == {}


def test_post_needs_yes_and_then_reaches_any_route(cli):
    invoke, fake = cli
    r = invoke("post", "/api/arm", "--data", '{"armed": false}')
    assert r.exit_code == 2 and fake.posted == {}
    r = invoke("post", "/api/arm", "--data", '{"armed": false}', "--yes")
    assert r.exit_code == 0, r.output
    assert fake.posted["/api/arm"] == {"armed": False}


def test_post_rejects_bad_json(cli):
    invoke, fake = cli
    r = invoke("post", "/api/arm", "--data", "{nope", "--yes")
    assert r.exit_code == 2 and fake.posted == {}


def test_get_passes_query(cli):
    invoke, _ = cli
    r = invoke("get", "/api/morning/report", "-q", "date=2026-12-19")
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["q"] == {"date": "2026-12-19"}


def test_logs_grep(cli):
    invoke, _ = cli
    r = invoke("logs", "--grep", "cooler")
    assert r.exit_code == 0
    assert "cooler" in r.output and "guider" not in r.output


def test_email_status(cli):
    invoke, _ = cli
    r = invoke("email-status", "--date", "2026-12-19")
    assert r.exit_code == 0 and "2026-12-19: sent" in r.output


def test_unreachable_exits_2(monkeypatch):
    fake = Fake(down={SERVE, DIRECT})
    monkeypatch.setattr(scope_cli, "_client", lambda url: _client(fake))
    from photonscript.cli import app
    r = CliRunner().invoke(app, ["scope", "get", "/api/arm"])
    assert r.exit_code == 2


# ---------------------------------------------------------------- admin shortcuts
def test_restart_needs_yes_then_posts_force(cli):
    invoke, fake = cli
    assert invoke("restart").exit_code == 2 and fake.posted == {}
    r = invoke("restart", "--force", "--yes")
    assert r.exit_code == 0, r.output
    assert fake.posted["/api/admin/service/restart"] == {"force": True}


def test_restart_refused_is_exit_1(monkeypatch):
    fake = Fake(status={"/api/admin/service/restart": 409})
    monkeypatch.setattr(scope_cli, "_client", lambda url: _client(fake))
    from photonscript.cli import app
    r = CliRunner().invoke(app, ["scope", "restart", "--yes"])
    assert r.exit_code == 1


def test_task_action_and_install(cli):
    invoke, fake = cli
    assert invoke("task", "run", "PhotonScript").exit_code == 2
    r = invoke("task", "run", "PhotonScript", "--yes")
    assert r.exit_code == 0, r.output
    assert fake.posted["/api/admin/tasks/action"] == {"name": "PhotonScript",
                                                      "action": "run"}
    r = invoke("task-install", "install-claude-keepalive.ps1", "--yes", "--", "-DryRun")
    assert r.exit_code == 0, r.output
    body = fake.posted["/api/admin/tasks/install"]
    assert body["script"] == "install-claude-keepalive.ps1" and body["args"] == ["-DryRun"]


def test_admin_logs_sends_the_source(cli):
    invoke, fake = cli
    r = invoke("admin-logs", "-s", "wrapper", "-n", "5")
    assert r.exit_code == 0, r.output
    req = fake.calls[-1]
    assert req.url.path == "/api/admin/logs"
    assert dict(req.url.params) == {"source": "wrapper", "lines": "5"}


@pytest.mark.parametrize("st,code,word", [
    ({"installed": True, "up": True, "stale": False, "age_s": 120}, 0, "UP"),
    ({"installed": True, "up": False, "stale": False, "age_s": 60, "down_min": 22.0,
      "action": "throttled", "note": "3 launches"}, 1, "DOWN 22.0"),
    ({"installed": True, "up": True, "stale": True, "age_s": 3600}, 1, "STALE"),
    ({"installed": False, "up": None, "stale": True}, 1, "not installed"),
])
def test_claude_status(monkeypatch, st, code, word):
    class F(Fake):
        def __call__(self, req):
            if req.url.path == "/api/claude-session":
                self.calls.append(req)
                return httpx.Response(200, json=st)
            return super().__call__(req)
    fake = F()
    monkeypatch.setattr(scope_cli, "_client", lambda url: _client(fake))
    from photonscript.cli import app
    r = CliRunner().invoke(app, ["scope", "claude-status"])
    assert r.exit_code == code and word in r.output
