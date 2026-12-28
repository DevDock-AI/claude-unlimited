"""Serving the official `grok` CLI from the pool.

`claude-unlimited grok` starts the real `grok` (Grok Build) with its chat
proxy URL pointed at this daemon (`/grok/v1`, see launch_env). grok then sends
the requests it would send xAI's chat proxy here, and the gateway forwards
each one to that proxy on one of the pool's Grok-subscription accounts.

Nothing is translated: grok already speaks the backend's dialect. As with
codex_cli.py this module is the small set of things a relay still has to get
right — which paths are relayed, which headers go upstream and back, and the
errors the CLI acts on. The Responses-stream helpers (account-bound reasoning,
usage tee, byte relay) are the Codex ones: same wire format. The decisions are
in docs/adr/0011-grok-subscription-backend.md; what is verified and what is
assumed about the CLI is listed there too.
"""

from __future__ import annotations

import http.client
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from . import grok_backend, openai_credential, self_launch
from .codex_cli import (  # noqa: F401  (re-exported: one implementation for both CLIs)
    UsageTee, error_body, has_account_bound_items, looks_like_refused_ciphertext, relay,
    strip_account_bound, usage_limit_body,
)
from .openai_bridge import DEFAULT_TIMEOUT_SECONDS, OpenAIBridgeError

BASE_PATH = "/grok/v1"
RESPONSES = "responses"
TOKEN_ENV = "CLAUDE_UNLIMITED_GROK_TOKEN"
HOME_LEAF = "grok-home"   # under APP_DIR: the GROK_HOME `claude-unlimited grok` runs with

# The paths the CLI calls on the chat proxy (observed in grok 1.0.92) and the
# one method each is relayed with. Only /responses carries a request body; the
# rest are reads, so a POST to them is refused rather than forwarded. Anything
# not listed is refused too: this is not an open proxy to xAI.
RELAYED_PATHS = {
    RESPONSES: ("POST",),
    "models": ("GET",),
    "settings": ("GET",),
    "user": ("GET",),
    "billing": ("GET",),
}

# Identity headers the CLI sends, forwarded unchanged so the backend sees the
# same client and conversation a direct session would: every `x-grok-*`, plus
# these.
_FORWARDED_REQUEST_HEADERS = ("user-agent", "accept", "content-type", "if-none-match", "x-xai-token-auth")
_RETURNED_RESPONSE_HEADERS = ("content-type", "x-request-id", "retry-after", "etag", "cache-control")
_RETURNED_RESPONSE_PREFIXES = ("x-grok-", "x-xai-")


def relayed_subpath(path: str) -> Optional[str]:
    """`/grok/v1/billing` -> `billing`, or None for a path under another prefix."""
    if not (path == BASE_PATH or path.startswith(BASE_PATH + "/")):
        return None
    return path[len(BASE_PATH):].strip("/")


def upstream_path(path: str, query: str = "") -> Optional[str]:
    """`/grok/v1/billing` + `format=credits` -> `/billing?format=credits`, or
    None for a path that is not relayed."""
    sub = relayed_subpath(path)
    if sub not in RELAYED_PATHS:
        return None
    return f"/{sub}" + (f"?{query}" if query else "")


def allowed_methods(path: str) -> tuple:
    """The methods relayed on `path`: ("POST",) for `/grok/v1/responses`,
    ("GET",) for the read-only ones, () for a path that is not relayed."""
    sub = relayed_subpath(path)
    return RELAYED_PATHS.get(sub, ()) if sub is not None else ()


def thread_key(parsed: dict, headers: dict) -> Optional[str]:
    """The conversation a request belongs to: the CLI's `x-grok-conv-id`."""
    lowered = {k.lower(): v for k, v in headers.items()}
    key = parsed.get("prompt_cache_key") if isinstance(parsed, dict) else None
    return (lowered.get("x-grok-conv-id") or (key if isinstance(key, str) else None)
            or lowered.get("x-grok-session-id") or None)


def outbound_headers(client_headers: dict, cred: openai_credential.StoredOpenAICredential,
                     content_length: Optional[int]) -> dict:
    lowered = {k.lower(): v for k, v in client_headers.items()}
    bearer = lowered.get("authorization", "").strip()
    local = bearer[len("Bearer "):].strip() if bearer.lower().startswith("bearer ") else bearer
    headers = {name: value for name, value in lowered.items()
               if value and (name in _FORWARDED_REQUEST_HEADERS or name.startswith("x-grok-"))}
    if local:       # never forward our own local credential upstream, in whatever form a header carries it
        headers = {name: value for name, value in headers.items() if local not in value}
    headers["Authorization"] = f"Bearer {cred.access_token}"
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
        headers.setdefault("Content-Type", "application/json")
    return headers


def client_response_headers(upstream_headers: dict) -> dict:
    out = {}
    for name, value in upstream_headers.items():
        lower = name.lower()
        if lower in _RETURNED_RESPONSE_HEADERS or lower.startswith(_RETURNED_RESPONSE_PREFIXES):
            out[lower] = value
    out.setdefault("content-type", "application/json")
    return out


def send(cred: openai_credential.StoredOpenAICredential, payload: Optional[bytes], headers: dict, *,
         method: str, path: str, timeout: float = DEFAULT_TIMEOUT_SECONDS):
    """One call to the Grok chat proxy; `path` is what upstream_path() made.
    Returns (status, headers, response, connection). Raises OpenAIBridgeError
    when the backend could not be reached at all."""
    from .upstream import _connect as upstream_connect

    parts = urlsplit(grok_backend.BASE_URL)
    try:
        conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout)
        conn._create_connection = upstream_connect
        conn.request(method, parts.path.rstrip("/") + path, body=payload, headers=headers)
        resp = conn.getresponse()
    except (OSError, http.client.HTTPException) as exc:
        raise OpenAIBridgeError(f"Could not reach {parts.hostname}: {exc}") from exc
    return resp.status, dict(resp.getheaders()), resp, conn


# ---- launching `grok` ----------------------------------------------------------------------

# Far longer than any sign-in takes, device code included, so a login still in
# progress in another terminal is never touched.
_ABANDONED_LOGIN_SECONDS = 3600


def sweep_login_dirs(root: Path, now: Optional[float] = None) -> None:
    """Removes what a killed `add-grok-account` left under `root`.

    That command deletes its throwaway GROK_HOME on every exit, but a kill or a
    closed terminal skips the cleanup and can leave a live token in auth.json.
    No Profile ever points into `root`. Best-effort."""
    cutoff = (time.time() if now is None else now) - _ABANDONED_LOGIN_SECONDS
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_symlink() and entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def home_dir(app_dir: Path) -> Path:
    return app_dir / HOME_LEAF


def seed_home(home: Path, user_home: Optional[Path] = None) -> None:
    """Creates the app-owned GROK_HOME and, once, copies the user's grok
    `config.toml` into it (read only: ~/.grok is never written) so their
    settings carry over. The credential file is deliberately not copied; the
    CLI writes its own provider token into this directory."""
    home.mkdir(parents=True, exist_ok=True)
    try:
        home.chmod(0o700)
    except OSError:
        pass
    target = home / "config.toml"
    source = (user_home or Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")) / "config.toml"
    if not target.exists() and source.is_file():
        try:
            shutil.copyfile(source, target)
            # The user's settings file can hold a token; keep it to its owner.
            target.chmod(0o600)
        except OSError:
            pass   # the settings are a convenience; a launch without them still works


def token_command() -> str:
    """The command grok runs to obtain its token (GROK_AUTH_PROVIDER_COMMAND):
    `claude-unlimited grok-token`, which prints TOKEN_ENV, the local credential
    the launcher put in the environment. Never a real xAI credential."""
    argv = self_launch.module_argv("grok-token")   # grok runs it in the user's project folder
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def launch_env(port: int, home: Path, token: str) -> dict:
    """The environment for one `grok` invocation: an app-owned home, the chat
    proxy pointed at this daemon over plain loopback http, and our own token
    command. Per invocation, so the user's ~/.grok and plain `grok` are never
    touched."""
    return {
        "GROK_HOME": str(home),
        "GROK_CLI_CHAT_PROXY_BASE_URL": f"http://127.0.0.1:{int(port)}{BASE_PATH}",
        "GROK_AUTH_PROVIDER_COMMAND": token_command(),
        TOKEN_ENV: token,
    }
