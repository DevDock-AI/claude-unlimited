"""Synthetic Grok material shared by the grok tests. Nothing here is a real
credential: tokens are made up, and a JWT is just three base64 parts."""
import base64
import json
import time

USER_ID = "user-synthetic-1"
CLIENT_ID = "client-synthetic-1"
ISSUER = "https://auth.x.ai"


def jwt(exp_offset: float = 3600.0) -> str:
    def part(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': time.time() + exp_offset})}.sig"


def auth_entry(**overrides) -> dict:
    entry = {
        "key": jwt(), "refresh_token": "refresh-synthetic", "expires_at": "2099-01-01T00:00:00Z",
        "auth_mode": "oidc", "oidc_issuer": ISSUER, "oidc_client_id": CLIENT_ID,
        "user_id": USER_ID, "email": "someone@example.test", "team_id": "team-synthetic",
    }
    entry.update(overrides)
    return entry


def auth_json(**overrides) -> str:
    return json.dumps({f"{ISSUER}::{CLIENT_ID}": auth_entry(**overrides)})
