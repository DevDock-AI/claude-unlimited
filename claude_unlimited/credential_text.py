"""What a stored credential may be made of, in one place.

A credential is sent as an HTTP header, so anything outside printable ASCII
cannot go out: a pasted "…", a zero-width space or a line break makes
http.client raise while the header is built, and for a line break its message
holds the whole key. Such a credential is refused when it is saved, and one
saved earlier is found before a request is built. No message here ever quotes
the credential, only where the character stands.
"""

from __future__ import annotations

from typing import Optional

from . import oauth_credential, openai_credential


class UnusableCredential(ValueError):
    """A credential no request can carry. The text is safe to show and log."""


def problem(value) -> Optional[str]:
    """Why `value` cannot be sent as a header, or None when it can."""
    if not isinstance(value, str) or not value:
        return "the credential is empty"
    for position, char in enumerate(value, start=1):
        if not " " <= char <= "~":
            what = "a line break" if char in "\r\n" else f"U+{ord(char):04X}"
            return (f"the credential holds a character no key or token contains ({what}, character {position} of "
                    f"{len(value)}); copy it again and save it once more")
    return None


def stored_problem(raw) -> Optional[str]:
    """`problem` for either stored shape: the bare token, or the JSON a login
    is kept as."""
    if not isinstance(raw, str):
        return "the credential is empty"
    account_id = openai_credential.decode(raw).account_id   # its own header on every ChatGPT request
    return problem(oauth_credential.decode(raw).access_token) or (problem(account_id) if account_id else None)


def checked(raw: str) -> str:
    """`raw` as it is, or UnusableCredential."""
    found = stored_problem(raw)
    if found is not None:
        raise UnusableCredential(found)
    return raw
