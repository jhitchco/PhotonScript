"""PS-315: the desktop's client for the scope PC's dashboard API.

The desktop reaches the scope's API directly over Tailscale (PS_SCOPE_URL,
the tailscale serve https address; PS_DEPLOY_URL, the direct :8100 address).
This module is the one place that knows how: it picks the first address that
answers /api/health, sends the remote CLI token (PS_REMOTE_CLI_TOKEN, or
PS_ADMIN_TOKEN when set) only in the X-PhotonScript-Token header, and never
prints it. The repo is public, so no address is ever a code default: both
come from the environment or the .env files PhotonScriptConfig reads.

`photonscript scope ...` (photonscript/scope_cli.py) is built on it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Optional

TOKEN_HEADER = "X-PhotonScript-Token"


class ScopeUnreachable(RuntimeError):
    """No scope address answered /api/health."""


class ScopeError(RuntimeError):
    """The scope answered with an error status."""

    def __init__(self, status: int, detail: str, path: str = ""):
        super().__init__(f"{path or 'request'}: {status} {detail}".strip())
        self.status = status
        self.detail = detail
        self.path = path


def env_value(name: str, env_files: Optional[Iterable[str]] = None) -> str:
    """`name` from the process environment, else from the .env files
    PhotonScriptConfig reads (later file wins, like pydantic); "" when unset.
    Same rules as shared.config.scope_url(), for any key."""
    val = os.environ.get(name)
    if val is None:
        if env_files is None:
            from photonscript.shared.config import PhotonScriptConfig
            env_files = PhotonScriptConfig.model_config.get("env_file") or ()
            if isinstance(env_files, (str, Path)):
                env_files = (env_files,)
        for f in env_files:
            try:
                lines = Path(f).read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for ln in lines:
                k, sep, v = ln.strip().partition("=")
                if sep and k.strip() == name:
                    val = v.split(" #")[0].strip().strip('"').strip("'")
    return (val or "").strip()


def default_urls(env_files: Optional[Iterable[str]] = None) -> list[str]:
    """The scope addresses to try, in order: PS_REMOTE_CLI_URL (an explicit
    override), PS_SCOPE_URL (tailscale serve https), PS_DEPLOY_URL (direct
    :8100). Blank and duplicate entries are dropped."""
    files = list(env_files) if env_files is not None else None
    out: list[str] = []
    for key in ("PS_REMOTE_CLI_URL", "PS_SCOPE_URL", "PS_DEPLOY_URL"):
        v = env_value(key, files).rstrip("/")
        if v and v not in out:
            out.append(v)
    return out


def default_token(env_files: Optional[Iterable[str]] = None) -> str:
    """PS_ADMIN_TOKEN when set (PS-316), else PS_REMOTE_CLI_TOKEN; "" when
    neither is set. Read routes work without one."""
    files = list(env_files) if env_files is not None else None
    return env_value("PS_ADMIN_TOKEN", files) or env_value("PS_REMOTE_CLI_TOKEN", files)


def _detail(r) -> str:
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        return (r.text or "")[:300]
    if isinstance(body, dict) and "detail" in body:
        d = body["detail"]
        return d if isinstance(d, str) else str(d)
    return str(body)[:300]


class ScopeClient:
    """A small httpx wrapper. `urls` is tried in order; the first one whose
    /api/health answers 200 is kept for the rest of the client's life."""

    def __init__(self, urls: Optional[list[str]] = None, token: Optional[str] = None,
                 *, client=None, timeout: float = 30.0):
        import httpx
        self.urls = [u.rstrip("/") for u in (urls if urls is not None else default_urls())
                     if u and u.strip()]
        self.token = (token if token is not None else default_token()).strip()
        self._own = client is None
        self._cl = client or httpx.Client(timeout=timeout)
        self.base: Optional[str] = None
        self.health: Optional[dict] = None
        self.tried: list[tuple[str, str]] = []

    # -- plumbing -------------------------------------------------------
    def close(self) -> None:
        if self._own:
            self._cl.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _headers(self) -> dict:
        return {TOKEN_HEADER: self.token} if self.token else {}

    def resolve(self) -> str:
        """The first address whose /api/health answers 200 (cached)."""
        if self.base:
            return self.base
        if not self.urls:
            raise ScopeUnreachable("no scope URL: set PS_SCOPE_URL (and PS_DEPLOY_URL) "
                                   "in this machine's .env, or pass --url")
        for u in self.urls:
            try:
                r = self._cl.get(f"{u}/api/health", timeout=15)
            except Exception as e:  # noqa: BLE001
                self.tried.append((u, type(e).__name__))
                continue
            if r.status_code == 200:
                self.base = u
                try:
                    self.health = r.json()
                except Exception:  # noqa: BLE001
                    self.health = None
                return u
            self.tried.append((u, f"HTTP {r.status_code}"))
        raise ScopeUnreachable("scope unreachable: " + "; ".join(
            f"{u} ({why})" for u, why in self.tried))

    def request(self, method: str, path: str, *, params: Optional[dict] = None,
                json: Any = None, timeout: Optional[float] = None):
        """The raw httpx.Response; raises ScopeUnreachable on transport
        errors. `path` must start with /api/."""
        path = normalize_path(path)
        if not path.startswith("/api/"):
            raise ValueError(f"{path}: only /api/ paths")
        base = self.resolve()
        kw: dict = {"params": params, "headers": self._headers()}
        if json is not None:
            kw["json"] = json
        if timeout is not None:
            kw["timeout"] = timeout
        try:
            return self._cl.request(method.upper(), f"{base}{path}", **kw)
        except Exception as e:  # noqa: BLE001
            raise ScopeUnreachable(f"{base}{path}: {type(e).__name__}") from e

    def get_json(self, path: str, params: Optional[dict] = None, **kw) -> Any:
        r = self.request("GET", path, params=params, **kw)
        if r.status_code >= 400:
            raise ScopeError(r.status_code, _detail(r), path)
        return r.json()

    def post_json(self, path: str, body: Any = None, params: Optional[dict] = None,
                  **kw) -> Any:
        r = self.request("POST", path, params=params,
                         json=body if body is not None else {}, **kw)
        if r.status_code >= 400:
            raise ScopeError(r.status_code, _detail(r), path)
        try:
            return r.json()
        except Exception:  # noqa: BLE001
            return {"status": r.status_code, "text": r.text[:2000]}

    # -- typed helpers ---------------------------------------------------
    def config_fields(self) -> dict[str, dict]:
        """GET /api/config flattened to {ENV_VAR: field} (secrets come back
        masked by the scope)."""
        out: dict[str, dict] = {}
        for grp in self.get_json("/api/config"):
            for f in grp.get("fields", []):
                out[f["env"]] = {**f, "group": grp.get("group")}
        return out


def normalize_path(path: str) -> str:
    """'/api/x', 'api/x' -> '/api/x'. Git Bash rewrites a '/api/x' argument
    into 'C:/Program Files/Git/api/x'; the part from '/api/' on is kept."""
    p = (path or "").strip().replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    i = p.find("/api/")
    return p[i:] if i > 0 else p


def config_lookup(fields: dict[str, dict], key: str) -> Optional[dict]:
    """A config field by env var, with or without the PS_ prefix, any case."""
    k = key.strip().upper()
    for cand in (k, "PS_" + k if not k.startswith("PS_") else k):
        if cand in fields:
            return fields[cand]
    return None


def parse_assignments(pairs: Iterable[str]) -> dict[str, str]:
    """["PS_X=1", "y=2"] -> {"PS_X": "1", "PS_Y": "2"}; ValueError on a pair
    without '='."""
    out: dict[str, str] = {}
    for p in pairs:
        k, sep, v = p.partition("=")
        if not sep or not k.strip():
            raise ValueError(f"{p!r}: expected KEY=VALUE")
        k = k.strip().upper()
        if not k.startswith("PS_"):
            k = "PS_" + k
        out[k] = v.strip()
    return out


def local_main_sha(repo: Optional[Path] = None) -> str:
    """origin/main's SHA in this checkout (no fetch); "" when git fails."""
    import subprocess
    repo = repo or Path(__file__).resolve().parents[1]
    try:
        r = subprocess.run(["git", "--no-optional-locks", "rev-parse", "origin/main"],
                           cwd=str(repo), capture_output=True, text=True, timeout=15)
    except Exception:  # noqa: BLE001
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""
