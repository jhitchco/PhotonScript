"""PS-315: `photonscript scope ...`, the desktop's admin CLI for the scope PC.

Every command talks to the scope's dashboard API over Tailscale through
photonscript.scope_client (PS_SCOPE_URL first, PS_DEPLOY_URL as the
fallback). Read commands need nothing more. Write commands (`config set`,
`post`, `run` with --confirm-write) need --yes, so a write is always a
deliberate act; there is no allowlist of which routes may be written
(2026-12-20, Jeremy: "there's no limit on administrative tasks").

    photonscript scope status
    photonscript scope config get PS_UNGUIDED_MAX_EXPOSURE_S
    photonscript scope config set PS_X=1 --yes
    photonscript scope logs --lines 100 --grep cooler
    photonscript scope report --date 2026-12-19
    photonscript scope get /api/nightplan
    photonscript scope post /api/arm --data '{"armed": false}' --yes
    photonscript scope run -- frame-check --last 3

Quote a live setting only after reading it here (`scope config get`),
never from memory or from another session's message.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date as _date, timedelta
from typing import List, Optional

import typer

from photonscript import scope_client as sc

scope_app = typer.Typer(
    name="scope",
    help="Admin the scope PC from the desktop through its dashboard API (PS-315).",
    no_args_is_help=True,
)
config_app = typer.Typer(help="Read or change the scope's live settings (/api/config).",
                         no_args_is_help=True)
scope_app.add_typer(config_app, name="config")

@scope_app.callback()
def _scope_root() -> None:
    """Admin the scope PC from the desktop through its dashboard API (PS-315)."""
    # Remote output carries non-cp1252 text (arrows, degree signs); a
    # redirected Windows console would crash on it.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass


_URL_HELP = ("Scope address (default: PS_REMOTE_CLI_URL, PS_SCOPE_URL, then "
             "PS_DEPLOY_URL from .env)")


def _out(s: str = "") -> None:
    print(s, flush=True)


def _err(s: str) -> None:
    print(s, file=sys.stderr, flush=True)


def _client(url: str) -> sc.ScopeClient:
    urls = [url] if url.strip() else None
    return sc.ScopeClient(urls)


def _dump(obj) -> None:
    _out(json.dumps(obj, indent=2, default=str))


def _run(fn):
    """Run fn(); map client errors to exit codes (2 unreachable, 1 HTTP
    error) with a one-line reason on stderr."""
    try:
        return fn()
    except sc.ScopeUnreachable as e:
        _err(f"scope: {e}")
        raise typer.Exit(2)
    except sc.ScopeError as e:
        _err(f"scope: {e}")
        raise typer.Exit(1)


def _require_yes(yes: bool, what: str) -> None:
    if not yes:
        _err(f"scope: {what} changes the scope PC; add --yes to do it")
        raise typer.Exit(2)


# ---------------------------------------------------------------- status
def status_summary(health: dict, arm: dict, main_sha: str) -> dict:
    """The facts `scope status` prints, as one dict (also its --json)."""
    commit = (health or {}).get("commit") or ""
    upd = (health or {}).get("update") or {}
    return {
        "version": (health or {}).get("version"),
        "commit": commit,
        "origin_main": main_sha or None,
        "behind_main": bool(main_sha and commit and commit != main_sha),
        "uptime_s": (health or {}).get("uptime_s"),
        "started_at": (health or {}).get("started_at"),
        "armer": (arm or {}).get("state") or (health or {}).get("armer"),
        "night_of": (arm or {}).get("night_of"),
        "guiding": (arm or {}).get("guiding"),
        "detail": (arm or {}).get("detail"),
        "pause": (arm or {}).get("pause"),
        "update_status": upd.get("status"),
        "update_reason": upd.get("reason") or None,
    }


def _fmt_uptime(s) -> str:
    try:
        s = int(float(s))
    except (TypeError, ValueError):
        return "?"
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    return f"{d}d {h}h {s // 60}m" if d else f"{h}h {s // 60}m"


@scope_app.command("status")
def status_cmd(
    url: str = typer.Option("", "--url", help=_URL_HELP),
    as_json: bool = typer.Option(False, "--json", help="Print JSON"),
):
    """Version, uptime, armer state, and whether the scope runs behind
    origin/main (an undeployed merge)."""
    def go():
        with _client(url) as c:
            c.resolve()
            arm = c.get_json("/api/arm")
            s = status_summary(c.health or {}, arm, sc.local_main_sha())
            s["url"] = c.base
            return s
    s = _run(go)
    if as_json:
        _dump(s)
        return
    _out(f"scope      {s['url']}")
    _out(f"version    {s['version']}  up {_fmt_uptime(s['uptime_s'])}")
    if s["origin_main"]:
        _out("main       " + (f"BEHIND origin/main {s['origin_main'][:7]} (undeployed merge)"
                              if s["behind_main"] else "up to date with origin/main"))
    _out(f"armer      {s['armer']}  night_of {s['night_of']}  guiding {s['guiding']}")
    if s["detail"]:
        _out(f"detail     {s['detail']}")
    if s["update_status"]:
        _out(f"update     {s['update_status']}"
             + (f" ({s['update_reason']})" if s["update_reason"] else ""))


# ---------------------------------------------------------------- config
@config_app.command("get")
def config_get(
    keys: Optional[List[str]] = typer.Argument(None, help="Env var names (PS_ prefix "
                                               "optional); none = every setting"),
    grep: str = typer.Option("", "--grep", help="Only settings whose name or label "
                             "matches this regex"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
    as_json: bool = typer.Option(False, "--json", help="Print JSON"),
):
    """The scope's LIVE settings (secrets come back masked). Read these
    before quoting a setting; never quote one from memory."""
    def go():
        with _client(url) as c:
            return c.config_fields()
    fields = _run(go)
    rows: list[dict] = []
    missing: list[str] = []
    if keys:
        for k in keys:
            f = sc.config_lookup(fields, k)
            (rows.append(f) if f else missing.append(k))
    else:
        rows = list(fields.values())
    if grep:
        rx = re.compile(grep, re.I)
        rows = [f for f in rows if rx.search(f["env"]) or rx.search(f.get("label", ""))]
    if as_json:
        _dump({"settings": {f["env"]: f["value"] for f in rows}, "unknown": missing})
    else:
        w = max([len(f["env"]) for f in rows] + [10])
        for f in rows:
            _out(f"{f['env']:<{w}}  {f['value']}")
        for k in missing:
            _err(f"scope: {k}: not a dashboard setting")
    if missing:
        raise typer.Exit(1)


@config_app.command("set")
def config_set(
    pairs: List[str] = typer.Argument(..., help="KEY=VALUE pairs (PS_ prefix optional)"),
    yes: bool = typer.Option(False, "--yes", help="Really write the scope's .env"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
    as_json: bool = typer.Option(False, "--json", help="Print JSON"),
):
    """Change live settings (POST /api/config, the dashboard's Settings
    save). Shows old -> new, then writes only with --yes."""
    try:
        want = sc.parse_assignments(pairs)
    except ValueError as e:
        _err(f"scope: {e}")
        raise typer.Exit(2)

    def go():
        with _client(url) as c:
            fields = c.config_fields()
            unknown = [k for k in want if k not in fields]
            if unknown:
                raise sc.ScopeError(400, "not dashboard settings: " + ", ".join(unknown),
                                    "/api/config")
            diff = {k: {"old": fields[k]["value"], "new": v} for k, v in want.items()}
            if not yes:
                return {"diff": diff, "written": False}
            res = c.post_json("/api/config", want)
            return {"diff": diff, "written": True, "result": res}
    out = _run(go)
    if as_json:
        _dump(out)
    else:
        for k, d in out["diff"].items():
            _out(f"{k}: {d['old']} -> {d['new']}")
        if out["written"]:
            _out("written: " + json.dumps(out.get("result"), default=str))
    if not out["written"]:
        _require_yes(False, "config set")


# ---------------------------------------------------------------- logs
@scope_app.command("logs")
def logs_cmd(
    lines: int = typer.Option(200, "--lines", "-n", help="Last N lines (max 2000)"),
    grep: str = typer.Option("", "--grep", help="Only lines matching this regex"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
):
    """The tail of the PhotonScript service log (GET /api/logs/tail)."""
    def go():
        with _client(url) as c:
            return c.get_json("/api/logs/tail", {"offset": -1, "lines": lines})
    res = _run(go)
    if res.get("missing"):
        _err("scope: the service log is missing on the scope PC")
        raise typer.Exit(1)
    rx = re.compile(grep, re.I) if grep else None
    for ln in res.get("lines", []):
        if rx is None or rx.search(ln):
            _out(ln.rstrip("\n"))


# ---------------------------------------------------------------- reports
def _night(date: str) -> str:
    if date:
        return date
    return (_date.today() - timedelta(days=1)).isoformat()


@scope_app.command("report")
def report_cmd(
    date: str = typer.Option("", "--date", help="Night (YYYY-MM-DD, default last night)"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
):
    """A night's report card (GET /api/morning/report?date=), as JSON."""
    _dump(_run(lambda: _with(url, lambda c: c.get_json(
        "/api/morning/report", {"date": _night(date)}))))


@scope_app.command("email-status")
def email_status_cmd(
    date: str = typer.Option("", "--date", help="Night (YYYY-MM-DD, default last night)"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
    as_json: bool = typer.Option(False, "--json", help="Print the whole bundle"),
):
    """Whether the after-action email for a night went out
    (GET /api/report/<date>/email-bundle, its "sent")."""
    d = _night(date)
    res = _run(lambda: _with(url, lambda c: c.get_json(f"/api/report/{d}/email-bundle")))
    if as_json:
        _dump(res)
    else:
        sent = res.get("sent")
        _out(f"{d}: " + ("sent" if sent is True else "NOT sent" if sent is False
                          else "no send recorded") + f"  ({res.get('subject', '')})")


@scope_app.command("probe")
def probe_cmd(url: str = typer.Option("", "--url", help=_URL_HELP)):
    """RC16 elongation probes tallied across nights (GET /api/night/probe)."""
    _dump(_run(lambda: _with(url, lambda c: c.get_json("/api/night/probe"))))


def _with(url: str, fn):
    with _client(url) as c:
        return fn(c)


# ---------------------------------------------------------------- raw
def _params(qs: Optional[List[str]]) -> dict:
    out: dict = {}
    for q in qs or []:
        k, sep, v = q.partition("=")
        if not sep:
            _err(f"scope: {q!r}: expected key=value")
            raise typer.Exit(2)
        out[k] = v
    return out


@scope_app.command("get")
def get_cmd(
    path: str = typer.Argument(..., help="API path, e.g. /api/nightplan"),
    query: Optional[List[str]] = typer.Option(None, "-q", "--query", help="key=value "
                                              "(repeatable)"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
):
    """GET any /api/ path and print the JSON."""
    p = _params(query)
    _dump(_run(lambda: _with(url, lambda c: c.get_json(path, p))))


@scope_app.command("post")
def post_cmd(
    path: str = typer.Argument(..., help="API path, e.g. /api/arm"),
    data: str = typer.Option("{}", "--data", "-d", help="JSON body"),
    query: Optional[List[str]] = typer.Option(None, "-q", "--query", help="key=value "
                                              "(repeatable)"),
    yes: bool = typer.Option(False, "--yes", help="Really send it"),
    timeout_s: float = typer.Option(120, "--timeout", help="Seconds to wait"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
):
    """POST to any /api/ path (arm, update, restart, cleanup, ...). Needs
    --yes. Prints the JSON reply; exits 1 on an HTTP error."""
    try:
        body = json.loads(data)
    except ValueError as e:
        _err(f"scope: --data is not JSON ({e})")
        raise typer.Exit(2)
    _require_yes(yes, f"POST {sc.normalize_path(path)}")
    p = _params(query)
    _dump(_run(lambda: _with(url, lambda c: c.post_json(path, body, p, timeout=timeout_s))))


# ---------------------------------------------------------------- remote CLI
@scope_app.command("run", context_settings={"allow_extra_args": True,
                                            "ignore_unknown_options": True})
def run_cmd(
    args: List[str] = typer.Argument(..., help="photonscript command and flags"),
    confirm_write: bool = typer.Option(False, "--confirm-write",
                                       help="Needed for write commands"),
    wait: bool = typer.Option(True, "--wait/--no-wait"),
    timeout_s: float = typer.Option(300, "--remote-timeout",
                                    help="Hard timeout on the scope PC (s)"),
    url: str = typer.Option("", "--url", help=_URL_HELP),
):
    """Run an allowlisted photonscript command on the scope PC (the remote
    CLI, same as `photonscript remote`). Put it after `--`."""
    from photonscript.cli import remote_run
    c = _client(url)
    try:
        base = _run(c.resolve)
        token = c.token
    finally:
        c.close()
    if not token:
        _err("scope: PS_REMOTE_CLI_TOKEN is not set in this machine's .env")
        raise typer.Exit(2)
    raise typer.Exit(remote_run(base, token, list(args), confirm_write=confirm_write,
                                timeout_s=timeout_s, wait=wait))
