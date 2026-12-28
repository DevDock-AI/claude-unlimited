"""Secret-store interface: set_token/get_token/delete_token/has_token, plus
store_in_use() and use_file_store() for the CLI.

The single point that knows which OS backend to use. Every other module
imports THIS package, never a specific backend module — see
docs/adr/0002-pluggable-secret-store-and-daemon-installer.md. Supporting a
new OS means adding a backend module and one branch here, with no call site
changes.
"""

from __future__ import annotations

import platform

_SYSTEM = platform.system()

if _SYSTEM == "Darwin":
    from .macos_keychain import delete_token, get_token, has_token, set_token
    # Human-readable name of the loaded backend, so callers (doctor) report the
    # truth instead of hardcoding one platform's name — that message claimed
    # "macOS Keychain" on every OS.
    BACKEND_NAME = "macOS Keychain"
elif _SYSTEM == "Linux":
    # UNVERIFIED — see linux_secretservice.py's module docstring.
    from .linux_secretservice import NAME as BACKEND_NAME
    from .linux_secretservice import delete_token, get_token, has_token, set_token, store_in_use, use_file_store
elif _SYSTEM == "Windows":
    # UNVERIFIED — see windows_dpapi.py's module docstring.
    from .windows_dpapi import delete_token, get_token, has_token, set_token
    BACKEND_NAME = "Windows DPAPI"
else:
    raise RuntimeError(
        f"No secret-store backend for {_SYSTEM!r}. Claude Unlimited supports "
        "macOS, Linux, and Windows — see "
        "docs/adr/0002-pluggable-secret-store-and-daemon-installer.md for how "
        "to add one."
    )

if _SYSTEM != "Linux":
    def store_in_use() -> str:
        """Where a credential saved now goes, as `doctor` prints it."""
        return f"{BACKEND_NAME} backend loaded"

    def use_file_store() -> str:
        """Keeps credentials in an encrypted file on this machine from now on
        and returns its directory. Only Linux has the choice."""
        raise RuntimeError(f"only Linux has a choice of store; this machine uses {BACKEND_NAME}")

__all__ = ["set_token", "get_token", "delete_token", "has_token", "store_in_use", "use_file_store", "BACKEND_NAME"]
