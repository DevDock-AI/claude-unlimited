"""The xAI Grok side of a Grok Profile: where it talks, how it identifies
itself, how its login is refreshed, and how a `grok login` credential is read.

Talks to the same backend the `grok` CLI (SuperGrok / Grok Build) does:
https://cli-chat-proxy.grok.com/v1/responses, the OpenAI Responses wire format
that openai_translate.py already speaks, authenticated with the OIDC access
token as a Bearer. See docs/adr/0011 for what is verified and what is assumed.

Stdlib only; shares openai_credential.py's storage shape and openai_login.py's
token exchange with the Codex side.
"""

from __future__ import annotations

import json
import platform
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import grok_observation, openai_credential, openai_login

BASE_URL = "https://cli-chat-proxy.grok.com/v1"
RESPONSES_URL = f"{BASE_URL}/responses"
API_BASE_URL = "https://api.x.ai/v1"          # an api_key Profile's default
ISSUER = "https://auth.x.ai"
TOKEN_ENDPOINT = f"{ISSUER}/oauth2/token"
# Only the version component of the User-Agent; nothing depends on the `grok`
# binary being the same version.
GROK_CLI_VERSION = "1.0.92"


class GrokAuthError(ValueError):
    """The credential `grok login` left behind is not usable."""


@dataclass(frozen=True)
class GrokLogin:
    access_token: str
    refresh_token: Optional[str]
    client_id: Optional[str]
    user_id: str         # xAI account id: the dedupe key
    email: Optional[str]
    team_id: Optional[str]
    expires_at: Optional[float] = None   # epoch seconds, from auth.json


def user_agent() -> str:
    return f"grok-cli/{GROK_CLI_VERSION} ({platform.system() or 'unknown'} {platform.machine() or 'unknown'})"


def build_headers(cred: openai_credential.StoredOpenAICredential, *, is_subscription: bool,
                  ids=None, turn_state=None, turn_index: Optional[int] = None) -> dict:
    """Request headers. A subscription login also carries the `x-grok-*`
    identity the CLI sends; `ids` (codex_state.ConversationIds) is the Claude
    Code conversation, mapped so the backend sees one stable conversation and
    session. An api_key Profile talks to api.x.ai, which wants the Bearer only.
    `turn_state` is Codex's sticky-routing token and has no Grok counterpart."""
    headers = {
        "Authorization": f"Bearer {cred.access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": user_agent(),
    }
    if not is_subscription:
        return headers
    headers.update({
        "x-grok-client-version": GROK_CLI_VERSION,
        "x-grok-req-id": str(uuid.uuid4()),
        "x-grok-conv-id": ids.thread_id if ids else str(uuid.uuid4()),
        "x-grok-session-id": ids.session_id if ids else str(uuid.uuid4()),
    })
    if ids is not None and ids.is_subagent:
        headers["x-grok-agent-id"] = ids.thread_id
    if turn_index is not None:
        headers["x-grok-turn-idx"] = str(turn_index)
    return headers


def refresh(cred: openai_credential.StoredOpenAICredential) -> "openai_login.RefreshedTokens":
    """The standard OIDC refresh_token grant, form-encoded, against the client
    id the login was issued to. The response shape is accepted loosely (JSON
    with access_token, optionally a rotated refresh_token); a missing
    refresh_token keeps the old one, as the caller does for Codex."""
    if not cred.refresh_token or not cred.client_id:
        raise openai_login.OpenAILoginError("This Grok login has no refresh token or client id; sign in again.")
    return openai_login.refresh_access_token(
        cred.refresh_token,
        endpoint=openai_login.TokenEndpoint(TOKEN_ENDPOINT, cred.client_id, form_encoded=True))


def read_login(auth_json: Path) -> GrokLogin:
    """The one login in a `grok login` auth.json (an isolated GROK_HOME, so it
    can only hold the account just added). Raises GrokAuthError for anything
    that is not that: no file, not JSON, no entry, more than one, or an entry
    missing the access token or the account id. Never returns a partial login."""
    try:
        data = json.loads(auth_json.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GrokAuthError("`grok login` did not write an auth.json.") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GrokAuthError(f"auth.json is not readable JSON: {exc}") from None
    if not isinstance(data, dict):
        raise GrokAuthError("auth.json is not a JSON object.")
    entries = [(k, v) for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("key"), str)]
    if not entries:
        raise GrokAuthError("auth.json holds no login.")
    if len(entries) > 1:
        raise GrokAuthError("auth.json holds more than one login; expected exactly the one just added.")
    key, entry = entries[0]
    token = entry["key"].strip()
    user_id = entry.get("user_id")
    if len(token) < 8 or not isinstance(user_id, str) or not user_id.strip():
        raise GrokAuthError("auth.json's login has no access token or account id.")
    client_id = entry.get("oidc_client_id")
    if not isinstance(client_id, str) or not client_id:
        _, sep, tail = key.partition("::")   # the entry is keyed `<issuer>::<client id>`
        client_id = tail if sep and tail else None

    expires = grok_observation._moment(entry.get("expires_at"))   # ISO, epoch seconds or milliseconds

    def text(name: str) -> Optional[str]:
        value = entry.get(name)
        return value if isinstance(value, str) and value else None

    return GrokLogin(access_token=token, refresh_token=text("refresh_token"), client_id=client_id,
                     user_id=user_id.strip(), email=text("email"), team_id=text("team_id"),
                     expires_at=expires.timestamp() if expires else None)


def credential_from_login(login: GrokLogin) -> openai_credential.StoredOpenAICredential:
    return openai_credential.StoredOpenAICredential(
        access_token=login.access_token, refresh_token=login.refresh_token,
        account_id=login.user_id, client_id=login.client_id, expires_at=login.expires_at)
